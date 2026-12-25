import asyncio
import os
import pathlib
from aiologger import Logger
import grpc
import yaml
from evalproto import eval_request_pb2, eval_connect_pb2, eval_config_pb2
from evalproto import eval_service_pb2_grpc
import secrets
import argparse
import google.oauth2.id_token
import google.auth.transport.requests
from util.config import SETUP_SCRIPT_FILES, iter_yaml_config_fields

_CLIENT_UPLOAD_PREFIX = "client_uploads"
_CLIENT_DATASET_DIR_PREFIX = "google3/client_uploads/dataset_directory"
_CLIENT_SETUP_DIR_PREFIX = "google3/client_uploads/setup_directory"
# Matches _MAX_GRPC_RECEIVE_MESSAGE_BYTES in eval_server.py (32 MiB).
_MAX_UPLOAD_BYTES = 32 * 1024 * 1024


def _resolve_local_path(raw_path: str, config_dir: str) -> str:
    """Resolves a local path from a run config against CWD or `config_dir`."""
    if os.path.isabs(raw_path) or os.path.exists(raw_path):
        return raw_path
    relative_to_config = os.path.join(config_dir, raw_path)
    if os.path.exists(relative_to_config):
        return relative_to_config
    return raw_path


def _safe_resource_address(raw_path: str, slot: int, used: set[str]) -> str:
    """Returns a safe relative resource address accepted by safe_resource_path."""
    if not os.path.isabs(raw_path) and not raw_path.startswith("//"):
        norm = os.path.normpath(raw_path).replace("\\", "/")
        parts = pathlib.PurePosixPath(norm).parts
        if (
            norm not in ("", ".")
            and not norm.startswith("/")
            and ".." not in parts
            and norm not in used
        ):
            used.add(norm)
            return norm

    basename = os.path.basename(os.path.normpath(raw_path)) or "dataset.json"
    if basename in (".", "..") or "\x00" in basename:
        basename = "dataset.json"
    candidate = f"{_CLIENT_UPLOAD_PREFIX}/{slot}_{basename}"
    while candidate in used:
        slot += 1
        candidate = f"{_CLIENT_UPLOAD_PREFIX}/{slot}_{basename}"
    used.add(candidate)
    return candidate


def _read_bounded_bytes(path: str, remaining: int, limit: int) -> bytes:
    """Reads `path` as bytes, raising ValueError if it exceeds `remaining`."""
    if remaining < 0 or os.path.getsize(path) > remaining:
        raise ValueError(
            f"Uploaded resources exceed {limit} bytes."
        )
    with open(path, "rb") as f:
        content = f.read(remaining + 1)
    if len(content) > remaining:
        raise ValueError(
            f"Uploaded resources exceed {limit} bytes."
        )
    return content


def iter_local_setup_files(setup_dir: str):
    """Yields relative addresses and local paths for database setup files."""
    if not setup_dir:
        return
    setup_dir = os.fspath(pathlib.Path(setup_dir))
    if os.path.islink(setup_dir) or not os.path.isdir(setup_dir):
        return
    for database in sorted(os.listdir(setup_dir)):
        database_dir = os.path.join(setup_dir, database)
        if os.path.islink(database_dir) or not os.path.isdir(database_dir):
            continue
        for group in sorted(os.listdir(database_dir)):
            group_dir = os.path.join(database_dir, group)
            if os.path.islink(group_dir) or not os.path.isdir(group_dir):
                continue
            for name in sorted(os.listdir(group_dir)):
                if group == "data":
                    if not name.endswith(".csv"):
                        continue
                elif name not in SETUP_SCRIPT_FILES:
                    continue
                path = os.path.join(group_dir, name)
                if not os.path.islink(path) and os.path.isfile(path):
                    yield f"{database}/{group}/{name}", path


def _collect_config_resources(
    config: dict,
    config_dir: str,
    *,
    initial_bytes: int = 0,
    max_upload_bytes: int | None = None,
) -> tuple[list[eval_config_pb2.Google3Resources], bool]:
    """Collects local dataset, YAML config, and database setup files for upload.

    Rewrites absolute or parent-traversal paths in `config` to safe relative
    resource addresses so the server confines them inside the session directory.
    Returns `(resources, mutated)`.
    """
    limit = _MAX_UPLOAD_BYTES if max_upload_bytes is None else max_upload_bytes
    total_bytes = initial_bytes
    if total_bytes > limit:
        raise ValueError(
            f"Uploaded resources exceed {limit} bytes."
        )
    resources: list[eval_config_pb2.Google3Resources] = []
    used_addresses: set[str] = set()
    addresses_by_realpath: dict[str, str] = {}
    mutated = False

    def _attach_file(raw_path: object, slot: int) -> tuple[object, bool]:
        nonlocal total_bytes
        if not isinstance(raw_path, str) or not raw_path.strip():
            return raw_path, False
        local_path = _resolve_local_path(raw_path, config_dir)
        if not os.path.isfile(local_path):
            return raw_path, False
        real_path = os.path.realpath(local_path)
        if real_path in addresses_by_realpath:
            address = addresses_by_realpath[real_path]
            return address, address != raw_path
        address = _safe_resource_address(raw_path, slot, used_addresses)
        content = _read_bounded_bytes(local_path, limit - total_bytes, limit)
        total_bytes += len(content)
        addresses_by_realpath[real_path] = address
        resources.append(
            eval_config_pb2.Google3Resources(address=address, content=content)
        )
        return address, address != raw_path

    dataset_config = config.get("dataset_config")
    if isinstance(dataset_config, str):
        new_path, changed = _attach_file(dataset_config, 0)
        if changed:
            config["dataset_config"] = new_path
            mutated = True
    elif isinstance(dataset_config, dict) and isinstance(
        dataset_config.get("prompts_file"), str
    ):
        new_path, changed = _attach_file(dataset_config["prompts_file"], 0)
        if changed:
            dataset_config["prompts_file"] = new_path
            mutated = True

    for mapping, key in iter_yaml_config_fields(config):
        value = mapping[key]
        if isinstance(value, list):
            for index, path in enumerate(value):
                value[index], changed = _attach_file(path, len(resources))
                mutated |= changed
        else:
            mapping[key], changed = _attach_file(value, len(resources))
            mutated |= changed

    dataset_dir = config.get("dataset_directory")
    if (
        config.get("dataset_format") == "bird-interact-format"
        and isinstance(dataset_dir, str)
        and dataset_dir.strip()
    ):
        local_dir = _resolve_local_path(dataset_dir, config_dir)
        if os.path.isdir(local_dir):
            for db_name in sorted(os.listdir(local_dir)):
                db_dir = os.path.join(local_dir, db_name)
                if os.path.islink(db_dir) or not os.path.isdir(db_dir):
                    continue
                for filename in (
                    f"{db_name}_schema.txt",
                    f"{db_name}_kb.jsonl",
                ):
                    file_path = os.path.join(db_dir, filename)
                    if os.path.islink(file_path) or not os.path.isfile(file_path):
                        continue
                    real_file = os.path.realpath(file_path)
                    if real_file in addresses_by_realpath:
                        continue
                    address = f"{_CLIENT_DATASET_DIR_PREFIX}/{db_name}/{filename}"
                    if address in used_addresses:
                        continue
                    content = _read_bounded_bytes(
                        file_path, limit - total_bytes, limit
                    )
                    total_bytes += len(content)
                    used_addresses.add(address)
                    addresses_by_realpath[real_file] = address
                    resources.append(
                        eval_config_pb2.Google3Resources(
                            address=address, content=content
                        )
                    )
            if dataset_dir != _CLIENT_DATASET_DIR_PREFIX:
                config["dataset_directory"] = _CLIENT_DATASET_DIR_PREFIX
                mutated = True

    setup_dir = config.get("setup_directory")
    if isinstance(setup_dir, str) and setup_dir.strip():
        local_setup_dir = _resolve_local_path(setup_dir, config_dir)
        for relative, path in iter_local_setup_files(local_setup_dir):
            address = f"{_CLIENT_SETUP_DIR_PREFIX}/{relative}"
            if address in used_addresses:
                raise ValueError("Duplicate database setup resource address.")
            content = _read_bounded_bytes(path, limit - total_bytes, limit)
            total_bytes += len(content)
            used_addresses.add(address)
            resources.append(eval_config_pb2.Google3Resources(
                address=address, content=content,
            ))
            config["setup_directory"] = _CLIENT_SETUP_DIR_PREFIX
            mutated = True

    return resources, mutated


def build_eval_config_request(
    experiment: str,
) -> eval_config_pb2.EvalConfigRequest:
    """Builds an EvalConfigRequest and attaches referenced local files."""
    with open(experiment, "rb") as f:
        data = f.read()
    request = eval_config_pb2.EvalConfigRequest()
    try:
        parsed = yaml.safe_load(data.decode("utf-8"))
    except (UnicodeDecodeError, yaml.YAMLError):
        request.yaml_config = data
        return request
    if not isinstance(parsed, dict):
        request.yaml_config = data
        return request

    config_dir = os.path.dirname(os.path.abspath(experiment))
    resources, mutated = _collect_config_resources(
        parsed, config_dir, initial_bytes=len(data)
    )
    yaml_bytes = (
        yaml.safe_dump(parsed, sort_keys=False).encode("utf-8")
        if mutated
        else data
    )
    total_bytes = len(yaml_bytes) + sum(len(r.content) for r in resources)
    if total_bytes > _MAX_UPLOAD_BYTES:
        raise ValueError(
            f"Uploaded resources exceed {_MAX_UPLOAD_BYTES} bytes."
        )
    request.yaml_config = yaml_bytes
    request.resources.extend(resources)
    return request


def get_id_token(audience):
    """
    Fetches an ID token for the specified audience.
    """
    # The request object is used to make the HTTP call to fetch the token
    request = google.auth.transport.requests.Request()

    # This will search for credentials in:
    # 1. Environment variables (GOOGLE_APPLICATION_CREDENTIALS)
    # 2. Metadata server (if running on GCP)
    token = google.oauth2.id_token.fetch_id_token(request, audience)

    return token


class EvalbenchClient:
    def __init__(self, endpoint: str):
        self.endpoint = endpoint
        if self.endpoint == "local":
            host = os.getenv("EVALBENCH_HOST", "localhost")
            port = os.getenv("PORT", "50051")
            address = f"{host}:{port}"
            if os.getenv("EVALBENCH_INSECURE", "").lower() == "true":
                self.channel = grpc.aio.insecure_channel(address)
            else:
                channel_creds = grpc.alts_channel_credentials()
                self.channel = grpc.aio.secure_channel(address, channel_creds)
        else:
            address = f"{self.endpoint}:443"
            id_token = get_id_token(f"https://{self.endpoint}")
            # 2. Create Call Credentialss
            # This puts the token in the 'authorization: Bearer <token>' header
            call_creds = grpc.access_token_call_credentials(id_token)

            # 3. Create SSL Channel Credentials
            # ID tokens require a secure (TLS) channel
            channel_creds = grpc.ssl_channel_credentials()

            # 4. Composite Credentials
            # Combine the SSL channel with the token-based call credentials
            composite_creds = grpc.composite_channel_credentials(
                channel_creds, call_creds)
            self.channel = grpc.aio.secure_channel(address, composite_creds)

        self.stub = eval_service_pb2_grpc.EvalServiceStub(self.channel)
        rpc_id = secrets.token_hex(16)
        self.metadata = grpc.aio.Metadata(
            ("client-rpc-id", rpc_id),
        )

    async def ping(self):
        request = eval_request_pb2.PingRequest()
        response = await self.stub.Ping(request, metadata=self.metadata)
        return response

    async def connect(self):
        request = eval_connect_pb2.EvalConnectRequest()
        request.client_id = "me"
        response = await self.stub.Connect(request, metadata=self.metadata)
        return response

    async def set_evalconfig(self, experiment: str):
        request = build_eval_config_request(experiment)
        response = await self.stub.EvalConfig(request, metadata=self.metadata)
        return response

    async def get_evalinputs(self):
        request = eval_request_pb2.EvalInputRequest()
        get_evalinputs_stream = self.stub.ListEvalInputs(
            request, metadata=self.metadata
        )
        while True:
            response = await get_evalinputs_stream.read()
            if response == grpc.aio.EOF:
                break
            yield response

    async def eval(self, evalinputs):
        eval_call = self.stub.Eval(metadata=self.metadata)
        for eval_input in evalinputs:
            await eval_call.write(eval_input)
        await eval_call.done_writing()
        response = await eval_call
        return response


async def run(experiment: str, endpoint: str) -> None:
    logger = Logger.with_default_handlers(name="evalbench-logger")
    evalbenchclient = EvalbenchClient(endpoint)
    response = await evalbenchclient.ping()
    logger.info(f"ping Returned: {response.response}")

    response = await evalbenchclient.connect()
    logger.info(f"connect Returned: {response.response}")

    response = await evalbenchclient.ping()
    logger.info(f"ping Returned: {response.response}")

    response = await evalbenchclient.set_evalconfig(experiment)
    logger.info(f"get_evalinput Returned: {response.response}")

    evalInputs = []
    async for response in evalbenchclient.get_evalinputs():
        evalInputs.append(response)
    logger.info(f"evalInputs: {len(evalInputs)}")
    response = await evalbenchclient.eval(evalInputs)
    logger.info(f"eval Returned: {response.response}")


async def main():
    logger = Logger.with_default_handlers(name="evalbench-logger")
    parser = argparse.ArgumentParser()
    parser.add_argument("--experiment", dest="experiment")
    parser.add_argument("--endpoint", dest="endpoint")
    known_args, _ = parser.parse_known_args()

    await run(known_args.experiment, known_args.endpoint)
    # get a set of all running tasks
    all_tasks = asyncio.all_tasks()
    # get the current tasks
    current_task = asyncio.current_task()
    # remove the current task from the list of all tasks
    all_tasks.remove(current_task)
    # report a message
    print(f"Main waiting for {len(all_tasks)} tasks...")
    # suspend until all tasks are completed
    if len(all_tasks) > 0:
        await asyncio.wait(all_tasks)
    await logger.shutdown()


if __name__ == "__main__":
    asyncio.run(main())
