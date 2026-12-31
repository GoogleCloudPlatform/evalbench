# Changelog

## [1.25.1](https://github.com/GoogleCloudPlatform/evalbench/compare/v1.25.0...v1.25.1) (2026-12-31)


### Bug Fixes

* **agent:** stop Claude Code and agy evaluations when plugin setup fails ([#846](https://github.com/GoogleCloudPlatform/evalbench/issues/846)) ([835f7f8](https://github.com/GoogleCloudPlatform/evalbench/commit/835f7f8a290f3ba7c066da23b7c195e5b57f5dac))
* **agent:** stop Gemini CLI and Codex cases on required setup failures ([#850](https://github.com/GoogleCloudPlatform/evalbench/issues/850)) ([11d1ccb](https://github.com/GoogleCloudPlatform/evalbench/commit/11d1ccbc195bb99cb3289b44cec70d7de55b4516))

## [1.25.0](https://github.com/GoogleCloudPlatform/evalbench/compare/v1.24.0...v1.25.0) (2026-12-29)


### Features

* **container:** run Antigravity CLI evaluations in per-case containers ([3b457fc](https://github.com/GoogleCloudPlatform/evalbench/commit/3b457fc28208fdf2add1ed0a585f61049048f146))
* **container:** run Antigravity CLI evaluations in per-case containers ([dd2a37c](https://github.com/GoogleCloudPlatform/evalbench/commit/dd2a37c8041e6e12569e44e737560aae9163b096))
* **container:** run Codex CLI evaluations in per-case containers ([41e8438](https://github.com/GoogleCloudPlatform/evalbench/commit/41e8438c35c90ea7f3f1ec9d8b2e54cb5fc5c2e3))
* **container:** run Codex CLI evaluations in per-case containers ([0cbd926](https://github.com/GoogleCloudPlatform/evalbench/commit/0cbd926189b403dc66af44a10f2217bb6201ecc5))
* **container:** run Gemini CLI evaluations in per-case containers ([65f7360](https://github.com/GoogleCloudPlatform/evalbench/commit/65f7360208dc65d5fcfd9b7e1b9878041d9bbc7b))
* **container:** run Gemini CLI evaluations in per-case containers ([f6391cb](https://github.com/GoogleCloudPlatform/evalbench/commit/f6391cb5fe54964857e2ff89f78123761fda1df8))
* **databases:** support configurable ip_type in AlloyDB connector ([96c7286](https://github.com/GoogleCloudPlatform/evalbench/commit/96c72866c7fd013069f732f67a114c3c56c265fb))
* **dataset:** support scenarios and scenario_pattern filters in evalbench-standard-format ([1d6a36b](https://github.com/GoogleCloudPlatform/evalbench/commit/1d6a36ba80046dfd931c446918ad9409a8470f72))


### Bug Fixes

* **agent:** preserve execution evidence across scorer failures ([50e5230](https://github.com/GoogleCloudPlatform/evalbench/commit/50e5230162b696099e46494ee6c55a67f6be5bcc))
* **agent:** report failed trial resets over gRPC ([#848](https://github.com/GoogleCloudPlatform/evalbench/issues/848)) ([05b01cc](https://github.com/GoogleCloudPlatform/evalbench/commit/05b01ccf7080c9742d05347446cbe15e4cc1dc55))
* **ci:** isolate release smoke gate in child Cloud Build ([#827](https://github.com/GoogleCloudPlatform/evalbench/issues/827)) ([0314448](https://github.com/GoogleCloudPlatform/evalbench/commit/031444813815014d2aa1877b7b2042bc83ac0642))
* **ci:** match auth release pin and report forced review timeouts ([9fe91c5](https://github.com/GoogleCloudPlatform/evalbench/commit/9fe91c5242f8ef80ab56215481d811a0b7abf8aa))
* **ci:** raise review agent API retries and emit error annotations ([a39b25a](https://github.com/GoogleCloudPlatform/evalbench/commit/a39b25ad26f65e6fb8f0407807d0f966f9144d4e))
* **ci:** raise review agent API retries and emit error annotations ([2f09c77](https://github.com/GoogleCloudPlatform/evalbench/commit/2f09c7779614def5bc2f701061d19a1cce476496))
* **ci:** report Gemini review timeouts and retry empty responses ([360f5aa](https://github.com/GoogleCloudPlatform/evalbench/commit/360f5aab7955899a3fc5749a8474c281bd0e5ca3))
* **ci:** report Gemini review timeouts and retry empty responses ([5f73635](https://github.com/GoogleCloudPlatform/evalbench/commit/5f73635d2edd89b73715110b9504fe3188c2e426))
* close job_id/nested-dict bypasses and use explicit server-mode flag ([78f7e8b](https://github.com/GoogleCloudPlatform/evalbench/commit/78f7e8bc4d9459e35ebb4e8b982b933fc339fc78))
* **codex:** validate cases before dispatch and exclude failed starts ([92f45a8](https://github.com/GoogleCloudPlatform/evalbench/commit/92f45a86ce6231416764ff605f5adde29a25b26e))
* **container:** confine session resource shipping and model configs ([54a688e](https://github.com/GoogleCloudPlatform/evalbench/commit/54a688e8c958df890f29b78892058fddf6022989))
* **container:** confine session resource shipping and model configs ([196b14b](https://github.com/GoogleCloudPlatform/evalbench/commit/196b14b405c38525b9751c48214e2e3533c9675f))
* **container:** frame result chunks against CRI log interleaving and raise prod pool cap to 150 ([ccd57ee](https://github.com/GoogleCloudPlatform/evalbench/commit/ccd57ee60a807bf77a29bb1749dff27ce57feabc))
* **container:** frame result chunks against CRI log interleaving and raise prod pool cap to 150 ([ed244c5](https://github.com/GoogleCloudPlatform/evalbench/commit/ed244c5c5c7d21ceabbcf8a5bc72876dcfcf0958))
* **container:** raise ConfinedFileTooLargeError in _ResourceShipper and drop dead queue pop ([5bba2a9](https://github.com/GoogleCloudPlatform/evalbench/commit/5bba2a9537be3fc901ae1d13130321426855ad3a))
* **databases:** run read-only Spanner queries on snapshot and let SDK retry Aborted ([aee3ba2](https://github.com/GoogleCloudPlatform/evalbench/commit/aee3ba20e5deaf8f6fce921b2e34a74df7d81e15))
* **dataset:** unify scenario filter helper and handle id=0 / empty filters ([df904b4](https://github.com/GoogleCloudPlatform/evalbench/commit/df904b45bddeb6440e5078b1fa87fe9e71c2041f))
* enforce Dataform repository ownership in download_and_zip and cloud scorers ([07574f4](https://github.com/GoogleCloudPlatform/evalbench/commit/07574f4fefbaa3fd45e87b6d5c4de16cc618b72e))
* **generators:** do not read an agent CLI prompt as an option ([#749](https://github.com/GoogleCloudPlatform/evalbench/issues/749)) ([247a7a3](https://github.com/GoogleCloudPlatform/evalbench/commit/247a7a39e3500950d41f108f3fb5279b05939c24))
* **generators:** restrict DEA local mode, omit cleartext ADC auth, and validate endpoint inputs ([7cfdd83](https://github.com/GoogleCloudPlatform/evalbench/commit/7cfdd83de030f73247ba3ec1fc5909a309ff7f07))
* **generators:** restrict DEA local mode, omit cleartext ADC auth, and validate endpoint inputs ([248830a](https://github.com/GoogleCloudPlatform/evalbench/commit/248830a4e68d1a788a17b3873e1c8954a67b5387))
* **generators:** validate Gemini CLI string skill paths ([#812](https://github.com/GoogleCloudPlatform/evalbench/issues/812)) ([dd1f68b](https://github.com/GoogleCloudPlatform/evalbench/commit/dd1f68b7c14b321a47365bfab250a4b9a7fb9da2))
* **k8s:** add optional caller-policy Secret ref and exit supervisord on FATAL ([#798](https://github.com/GoogleCloudPlatform/evalbench/issues/798)) ([1f80215](https://github.com/GoogleCloudPlatform/evalbench/commit/1f802150f497ab71386ec26fb9973e75129b39c4))
* **mcp_readability:** record per-endpoint failures instead of aborting the run ([a2daa58](https://github.com/GoogleCloudPlatform/evalbench/commit/a2daa589eeb350d045c94d61dfd7aa6dce828604))
* **mcp_readability:** record per-endpoint failures instead of aborting the run ([2b240fd](https://github.com/GoogleCloudPlatform/evalbench/commit/2b240fd0769ceb64bd796d52038981f17dea2183))
* **mcp:** address review feedback on orchestrator validation, cleanup, and docs ([021d2be](https://github.com/GoogleCloudPlatform/evalbench/commit/021d2bef3d6aab15aa76e81972e2e46257f871b2))
* **mcp:** apply server restrictions and SSRF guard to mcp_client ([#825](https://github.com/GoogleCloudPlatform/evalbench/issues/825)) ([7a80482](https://github.com/GoogleCloudPlatform/evalbench/commit/7a80482701d33b727254a345e9d09a0070712f08))
* **mcp:** restrict McpToolsGenerator sources and add SSRF guard in server mode ([14086fe](https://github.com/GoogleCloudPlatform/evalbench/commit/14086fee2330f9c0a6320fa1d3eaf16275413ddd))
* **mcp:** restrict McpToolsGenerator sources and add SSRF guard in server mode ([8ccb46e](https://github.com/GoogleCloudPlatform/evalbench/commit/8ccb46e4d3c9dccd9cb4bb05bb106d5406cf3983))
* **mcp:** send Google credentials only to googleapis.com hosts ([#748](https://github.com/GoogleCloudPlatform/evalbench/issues/748)) ([cc0b8b9](https://github.com/GoogleCloudPlatform/evalbench/commit/cc0b8b9fcd0c8b5b1949687a3cd922e0f92e819b))
* **reporting:** add write-time secret redaction before persisting outputs ([#822](https://github.com/GoogleCloudPlatform/evalbench/issues/822)) ([ffdf7b6](https://github.com/GoogleCloudPlatform/evalbench/commit/ffdf7b6ee3ef6c3ca7ee97d3b7fa7ba8177e71c0))
* **security:** close residual cache scope, proxy fallback, and CLI session gaps ([#808](https://github.com/GoogleCloudPlatform/evalbench/issues/808)) ([1e276c1](https://github.com/GoogleCloudPlatform/evalbench/commit/1e276c1c2880b73991aeaa7a0c727d1dda1c8272))
* **security:** enforce Secret Manager path validation, allowlists, and sink guards ([#821](https://github.com/GoogleCloudPlatform/evalbench/issues/821)) ([29f0813](https://github.com/GoogleCloudPlatform/evalbench/commit/29f0813d0ae8157183400644d0ef4ce18afc4337))
* **server:** add default-off opt-in settings for host-executed scorers ([#826](https://github.com/GoogleCloudPlatform/evalbench/issues/826)) ([a2eb30d](https://github.com/GoogleCloudPlatform/evalbench/commit/a2eb30d6a7f927b712d2a37e46ba7e6012b851fd))
* **server:** add script caller allowlist and confine script paths to session_dir ([#797](https://github.com/GoogleCloudPlatform/evalbench/issues/797)) ([f46479b](https://github.com/GoogleCloudPlatform/evalbench/commit/f46479b3c9e6ddc9984c82593bc055ae4b2cfa16))
* **server:** avoid forking gRPC workers during database setup ([#851](https://github.com/GoogleCloudPlatform/evalbench/issues/851)) ([9c0f93c](https://github.com/GoogleCloudPlatform/evalbench/commit/9c0f93ce902c42218cb5c5b077df04b8d1f84ebe))
* **server:** confine database setup files to the caller session ([#839](https://github.com/GoogleCloudPlatform/evalbench/issues/839)) ([32cb247](https://github.com/GoogleCloudPlatform/evalbench/commit/32cb247530f340e7ea50516e88f8566a4caf3ddc))
* **server:** confine dataset_config paths to caller session directory ([#814](https://github.com/GoogleCloudPlatform/evalbench/issues/814)) ([1f796b4](https://github.com/GoogleCloudPlatform/evalbench/commit/1f796b468d99e6a0ceb1f82df6493c55c571cd88))
* **server:** confine run config YAML files to the caller session ([#838](https://github.com/GoogleCloudPlatform/evalbench/issues/838)) ([55b4edc](https://github.com/GoogleCloudPlatform/evalbench/commit/55b4edcd77c968d277cb6916ff1264d4c785a86f))
* **server:** harden session lifecycle, ALTS ownership, and client ID entropy ([#807](https://github.com/GoogleCloudPlatform/evalbench/issues/807)) ([f25c21a](https://github.com/GoogleCloudPlatform/evalbench/commit/f25c21a0a5770c8baf216be845eb0c61d8958924))
* **server:** limit env vars forwarded to setup and teardown scripts ([#799](https://github.com/GoogleCloudPlatform/evalbench/issues/799)) ([5e2b5f2](https://github.com/GoogleCloudPlatform/evalbench/commit/5e2b5f2aba51d71518412a722b82fb9de7cb60e1))
* **server:** protect active sessions from 3h reaper with an 8h cap ([#810](https://github.com/GoogleCloudPlatform/evalbench/issues/810)) ([cca7799](https://github.com/GoogleCloudPlatform/evalbench/commit/cca779977fd5454ec8d84e0b8735c49c86f879ef))
* **server:** run Eval teardown after cancellation and errors ([#840](https://github.com/GoogleCloudPlatform/evalbench/issues/840)) ([d4d1be5](https://github.com/GoogleCloudPlatform/evalbench/commit/d4d1be555e9d30f0bd69f442c7b5d2bd03bdfff7))
* **server:** run setup/teardown scripts off event loop with timeout and fail-fast ([#756](https://github.com/GoogleCloudPlatform/evalbench/issues/756)) ([af5c515](https://github.com/GoogleCloudPlatform/evalbench/commit/af5c5156d78716686a51cdf005f47bbc4d1ae3b3))
* **spanner:** handle row-returning DML, cap Aborted retries in run_in_transaction, and rollback on 503 ([2363902](https://github.com/GoogleCloudPlatform/evalbench/commit/23639028f9142d9bc293ab1c68c90e76c5dbdd7c))
* **spanner:** match GOOGLESQL dialect, parse CTE grammar for DML detection, and reset _tx_logic state ([c13714a](https://github.com/GoogleCloudPlatform/evalbench/commit/c13714ae114952c7c25d441e44a45124097f78e3))
* **spanner:** use sqlglot tokenizer for DML detection, avoid string-error retries, and add _tx_logic tests ([e149612](https://github.com/GoogleCloudPlatform/evalbench/commit/e14961265f220dc6bb40e53e69b625564dbba6fd))
* **util:** add session path confinement helpers and server latch ([ce5218d](https://github.com/GoogleCloudPlatform/evalbench/commit/ce5218d28c31fff635963b092eea7d97b0d317c0))
* **util:** add session path confinement helpers and server latch ([d363c2a](https://github.com/GoogleCloudPlatform/evalbench/commit/d363c2a3ea18d19eb52c7be7c2bc636e7ccd4bca))
* **util:** retry ResourceExhaustedError even when execs_per_minute is unset ([3752b2d](https://github.com/GoogleCloudPlatform/evalbench/commit/3752b2df502b3ea24701e6bfd97c2c2ad2a3bf79))
* **viewer:** avoid inheriting older AI scores for pending Status rows ([d4b00c8](https://github.com/GoogleCloudPlatform/evalbench/commit/d4b00c8ebc74f72bec7d057aae74d751821d853b))
* **viewer:** distinguish scored zero from pending AI scores on List ([a96147f](https://github.com/GoogleCloudPlatform/evalbench/commit/a96147fc85e516ab4385339f27eee90226e13977))
* **viewer:** ignore invalid Status refresh timestamps ([d35c4ab](https://github.com/GoogleCloudPlatform/evalbench/commit/d35c4abbee4fc2ea16daaad92b598e49ae849d0e))
* **viewer:** keep the requested job count when switching tabs ([3eb2ba4](https://github.com/GoogleCloudPlatform/evalbench/commit/3eb2ba40bc11d2364af16999679ad7ea550efc45))
* **viewer:** preserve numeric job IDs on the List tab ([838af0f](https://github.com/GoogleCloudPlatform/evalbench/commit/838af0f7b02cd867682f81f18600b97a70eaabf1))
* **viewer:** refresh cache timestamps and keep the last good list ([5c140d1](https://github.com/GoogleCloudPlatform/evalbench/commit/5c140d163bbdc87c0250eb68f5a16eb4683d7f9e))
* **viewer:** refresh cache timestamps and keep the last good list ([45f8576](https://github.com/GoogleCloudPlatform/evalbench/commit/45f8576cf40a62de09348d34c1f883d062d56842))
* **viewer:** skip directory scans on startup and direct job links ([a6370b2](https://github.com/GoogleCloudPlatform/evalbench/commit/a6370b2d338fcb0ba5b1be6ae24230acc6fdda42))
* **viewer:** speed up initial load and refresh cached results ([af7b8db](https://github.com/GoogleCloudPlatform/evalbench/commit/af7b8db8b10b31c40b5a2448968470a438730af8))

## [1.24.0](https://github.com/GoogleCloudPlatform/evalbench/compare/v1.23.0...v1.24.0) (2026-12-15)


### Features

* **ci:** switch PR review agent to Antigravity SDK instead of gemini cli ([0c1b3f0](https://github.com/GoogleCloudPlatform/evalbench/commit/0c1b3f01c89a28d08d65e1cbc9d981198cf032eb))
* **ci:** switch PR review agent to Antigravity SDK with REST review posting ([ed8a11c](https://github.com/GoogleCloudPlatform/evalbench/commit/ed8a11cdffb772030d3de2df35cc176911269f6b))
* **container:** add EVALBENCH_CONTAINERIZATION_ENABLED server kill switch ([70103c2](https://github.com/GoogleCloudPlatform/evalbench/commit/70103c288d613ed4205223f5fbe2be0d58301558))
* **container:** add EVALBENCH_CONTAINERIZATION_ENABLED server kill switch ([f0cde44](https://github.com/GoogleCloudPlatform/evalbench/commit/f0cde44e8ec423963c2979c6570a1e1441a8cfd3))
* **container:** add GKE worker-pool setup, RBAC manifests, example config, and docs ([4dbf797](https://github.com/GoogleCloudPlatform/evalbench/commit/4dbf7970a554fe163ee17090886e0bad075a57f0))
* **container:** add GKE worker-pool setup, RBAC manifests, example config, and docs ([db97367](https://github.com/GoogleCloudPlatform/evalbench/commit/db97367f96b13afd8db0be1f327db4ed6783f5b6))
* **container:** cap worker-pool slot wait and return RESOURCE_EXHAUSTED on saturation ([8a786cb](https://github.com/GoogleCloudPlatform/evalbench/commit/8a786cbfac15189b4481432b08144890103ecb91))
* **container:** cap worker-pool slot wait and return RESOURCE_EXHAUSTED on saturation ([45b4484](https://github.com/GoogleCloudPlatform/evalbench/commit/45b4484fdbaf4236c37a7b93fa62036b88437b19))
* **container:** manage worker pools on the server and accept boolean containerization ([3d0d996](https://github.com/GoogleCloudPlatform/evalbench/commit/3d0d996e985fcab1ec8901e72de89578f1da74d6))
* **container:** manage worker pools on the server and accept boolean containerization ([380112e](https://github.com/GoogleCloudPlatform/evalbench/commit/380112e2f4c64a94b6eefdb3f62da0be13503b22))
* **scorers:** use the same goal_completion sub-goals in each trial of a scenario ([#766](https://github.com/GoogleCloudPlatform/evalbench/issues/766)) ([bf75fbd](https://github.com/GoogleCloudPlatform/evalbench/commit/bf75fbd49fc1274fdbbcae3975a3775697b8da07))
* **viewer:** show the min, median, and max of the numeric metrics ([#745](https://github.com/GoogleCloudPlatform/evalbench/issues/745)) ([0d3ab33](https://github.com/GoogleCloudPlatform/evalbench/commit/0d3ab3336effd71ce44634412d5b3c06507e926d))


### Bug Fixes

* **agent_cli:** isolate credentials in shared sandbox and write owner-only files ([#779](https://github.com/GoogleCloudPlatform/evalbench/issues/779)) ([f8d2a8e](https://github.com/GoogleCloudPlatform/evalbench/commit/f8d2a8ea1eed209b7441be26c3ce19cbe7f23cb3))
* **ci:** check /readyz in the GKE release step ([#789](https://github.com/GoogleCloudPlatform/evalbench/issues/789)) ([5ca56db](https://github.com/GoogleCloudPlatform/evalbench/commit/5ca56db40044fa9d210743d677f717bbc2c6e601))
* **ci:** harden head SHA consistency and file/fallback edge cases in PR reviewer ([f919081](https://github.com/GoogleCloudPlatform/evalbench/commit/f919081f6e26a1908b64d81f764016342ebf0450))
* **ci:** harden WIF credential deny policy, project env fallback, and fork PR guard ([43b5d1d](https://github.com/GoogleCloudPlatform/evalbench/commit/43b5d1d71c4c209dac099a0d2808ce8dfbfc61cf))
* **ci:** keep the release helpers and state away from the smoke gate ([#737](https://github.com/GoogleCloudPlatform/evalbench/issues/737)) ([420a965](https://github.com/GoogleCloudPlatform/evalbench/commit/420a965c88c8840020503720225ed5485d1e62ae))
* **ci:** push harness cache image only after verify passes ([#770](https://github.com/GoogleCloudPlatform/evalbench/issues/770)) ([7e9052c](https://github.com/GoogleCloudPlatform/evalbench/commit/7e9052c10241778a57dad62943ce5d2a8c93cf27))
* **ci:** remove pull_request_target trigger to satisfy zizmor scan ([cbfde31](https://github.com/GoogleCloudPlatform/evalbench/commit/cbfde311fcb954d62378f729a0a8c303547b786d))
* **container:** harden kill-switch startup checks, reporting override, tests, and docs ([8d35afc](https://github.com/GoogleCloudPlatform/evalbench/commit/8d35afc7b7cb73cf2d63b1613afa3edefb784b32))
* **container:** harden kill-switch startup checks, reporting override, tests, and docs ([16c61f0](https://github.com/GoogleCloudPlatform/evalbench/commit/16c61f046edffd4afac1e06155952145e8904487))
* **container:** keep answer keys off case pods and reject failed-job payloads ([9e2212c](https://github.com/GoogleCloudPlatform/evalbench/commit/9e2212cd1aa71745a9ea6f14fb95aae173bfd2be))
* **container:** keep answer keys off case pods and reject failed-job payloads ([5073707](https://github.com/GoogleCloudPlatform/evalbench/commit/50737075035adc9c52b169e5904b397462c26aef))
* **container:** start the eval server of the local container with --localhost ([#788](https://github.com/GoogleCloudPlatform/evalbench/issues/788)) ([1c11e34](https://github.com/GoogleCloudPlatform/evalbench/commit/1c11e3409224bbb52ee1a9ff24173b2de0f72610))
* **databases:** remove mysql.* SELECT grant from MySQL DQL user ([e1ff6a7](https://github.com/GoogleCloudPlatform/evalbench/commit/e1ff6a79ce16fb9322d0b6e727b0c82d47fc2b40))
* **databases:** remove mysql.* SELECT grant from MySQL DQL user ([a52e80e](https://github.com/GoogleCloudPlatform/evalbench/commit/a52e80ea569aa3664fd8488b83cabe5faf199b93))
* **deps:** remove the unused pyOpenSSL pin and update packages with advisories ([#747](https://github.com/GoogleCloudPlatform/evalbench/issues/747)) ([624c8e7](https://github.com/GoogleCloudPlatform/evalbench/commit/624c8e7b833e19984f9eea4710589a2dad9baae6))
* **evaluator:** prevent TrialSnapshot from following symlinks on save and restore ([#767](https://github.com/GoogleCloudPlatform/evalbench/issues/767)) ([3366c61](https://github.com/GoogleCloudPlatform/evalbench/commit/3366c6187b1d72c0d85e17b66a6e539426618b4f))
* **gemini_cli:** bump pinned @google/gemini-cli to 0.73.0 ([#777](https://github.com/GoogleCloudPlatform/evalbench/issues/777)) ([0cdcb08](https://github.com/GoogleCloudPlatform/evalbench/commit/0cdcb080c9fbc8ed3f62f488ddef7a4fb6670dc7))
* **generators:** validate project_id and location in QueryDataAPIGene… ([200b758](https://github.com/GoogleCloudPlatform/evalbench/commit/200b7583b69381123733395babcf5a4570bea99c))
* **generators:** validate project_id and location in QueryDataAPIGenerator ([52d8f7a](https://github.com/GoogleCloudPlatform/evalbench/commit/52d8f7a419611dfb06c731e97e3b4d702696c50e))
* **k8s:** mount 200Gi ephemeral disk for /tmp/uv-cache and resize prod server ([#796](https://github.com/GoogleCloudPlatform/evalbench/issues/796)) ([762400f](https://github.com/GoogleCloudPlatform/evalbench/commit/762400fa6d211a2f3dff495106af6fea16c7fc51))
* **reporting:** isolate reporting errors and temp-file cleanup in EvalService ([#753](https://github.com/GoogleCloudPlatform/evalbench/issues/753)) ([9d7ad1a](https://github.com/GoogleCloudPlatform/evalbench/commit/9d7ad1a0ebd169652a097606d606e182210e4391))
* **reporting:** keep planned agent trials in reports when scores are empty ([92d746a](https://github.com/GoogleCloudPlatform/evalbench/commit/92d746a32c79c3b7c4f282b61dd884ac498a8374))
* **reporting:** retain planned trials when scores are empty ([7e7af39](https://github.com/GoogleCloudPlatform/evalbench/commit/7e7af399c38b70747f15a032172140748e45c980))
* **reporting:** skip hardlinks and validate blob_name in GCS artifact uploads ([2b61741](https://github.com/GoogleCloudPlatform/evalbench/commit/2b617410707d223a09e63de591dd67a458cabe5a))
* **reporting:** skip hardlinks and validate blob_name in GCS artifact uploads ([0a7b20c](https://github.com/GoogleCloudPlatform/evalbench/commit/0a7b20c7ec170ac0f1a9af6dcb628a7d3b158175))
* **scorers:** handle duplicate SQL rows in RecallMatcher ([aa836c2](https://github.com/GoogleCloudPlatform/evalbench/commit/aa836c20484b24496866e769251d48982a47d78a))
* **scorers:** ignore duplicate rows in recall match ([72d8b73](https://github.com/GoogleCloudPlatform/evalbench/commit/72d8b737283f609600f80e348083c97428bbf3ae))
* **scorers:** prevent SKILL.md symlink leaks and FIFO hangs in SkillsBestPractices ([69afb32](https://github.com/GoogleCloudPlatform/evalbench/commit/69afb3296967c912ebaa37640b211b6e00bfdd53))
* **scorers:** prevent SKILL.md symlink leaks and FIFO hangs in SkillsBestPractices ([a55ee91](https://github.com/GoogleCloudPlatform/evalbench/commit/a55ee91fbfcdc38bf7682ed225388eb3952a473f))
* **server:** limit the callers of the eval server to an allowlist ([#787](https://github.com/GoogleCloudPlatform/evalbench/issues/787)) ([106cfcf](https://github.com/GoogleCloudPlatform/evalbench/commit/106cfcfad5f414303a34e9f4f18ccb5cea9bf4dd))
* **server:** limit the custom classes that the eval server loads ([#734](https://github.com/GoogleCloudPlatform/evalbench/issues/734)) ([1a8f246](https://github.com/GoogleCloudPlatform/evalbench/commit/1a8f2467413b14974e8ba069bdb1f7a8c5493c83))
* **server:** offload EvalConfig off event loop and harden gRPC limit tests ([6b2e16a](https://github.com/GoogleCloudPlatform/evalbench/commit/6b2e16a009d3a6c6c183bb192c4b7c624e6aa6d2))
* **server:** raise gRPC max receive message size to 32 MiB ([aceb10f](https://github.com/GoogleCloudPlatform/evalbench/commit/aceb10f690132c65c10616abe6389610142a1f94))
* **server:** raise gRPC max receive message size to 32 MiB ([4285da3](https://github.com/GoogleCloudPlatform/evalbench/commit/4285da3bbf30d3632ccf812718399d7f91a528cf))
* **server:** reject !ENV tags in client configs and isolate SafeLoader ([#769](https://github.com/GoogleCloudPlatform/evalbench/issues/769)) ([41af9f1](https://github.com/GoogleCloudPlatform/evalbench/commit/41af9f1bace3ea1fc68676ec5ba20d5d8fca7541))
* **server:** remove unused CLOUD_RUN insecure-port branch ([#795](https://github.com/GoogleCloudPlatform/evalbench/issues/795)) ([e44be1f](https://github.com/GoogleCloudPlatform/evalbench/commit/e44be1f0a7e108a5b720401c5d2da3c89bbb394a))

## [1.23.0](https://github.com/GoogleCloudPlatform/evalbench/compare/v1.22.0...v1.23.0) (2026-12-08)


### Features

* **agent:** add the suite stats across trials to summary.csv ([#715](https://github.com/GoogleCloudPlatform/evalbench/issues/715)) ([bbc7745](https://github.com/GoogleCloudPlatform/evalbench/commit/bbc7745b739b04dc6e9e7bd3a555768d458d0676))
* **agent:** store the run stats in BigQuery ([#716](https://github.com/GoogleCloudPlatform/evalbench/issues/716)) ([c2cca07](https://github.com/GoogleCloudPlatform/evalbench/commit/c2cca07e71f2e1ec844ed94cbca20d1472c912b7))
* **agent:** write run_stats.csv with the stats of each scenario ([#713](https://github.com/GoogleCloudPlatform/evalbench/issues/713)) ([79311db](https://github.com/GoogleCloudPlatform/evalbench/commit/79311db51f6e1993ef09515d5edd8a28bff34f1d))
* **container:** run agent eval cases in their own containers when the run config enables it ([de8031b](https://github.com/GoogleCloudPlatform/evalbench/commit/de8031b1362076d62d716ab6184ae937efe04df0))
* **container:** run agent eval cases in their own containers when the run config enables it ([056a05f](https://github.com/GoogleCloudPlatform/evalbench/commit/056a05f75273ec84473061b4701d600290f8dd32))
* **container:** upload each case pod's sandbox archive to GCS ([53e0822](https://github.com/GoogleCloudPlatform/evalbench/commit/53e08227d68fc21875501a172fcf86095d8151f2))
* **container:** upload each case pod's sandbox archive to GCS ([49fc879](https://github.com/GoogleCloudPlatform/evalbench/commit/49fc8795bbcb463cd8d933458801c8c81d39d312))
* **viewer:** show the stats across trials on the Dashboard and Stability tabs ([#754](https://github.com/GoogleCloudPlatform/evalbench/issues/754)) ([ab54007](https://github.com/GoogleCloudPlatform/evalbench/commit/ab5400781966befa63995c1ad8d0b6ea6d190505))


### Bug Fixes

* **container:** fix PR [#757](https://github.com/GoogleCloudPlatform/evalbench/issues/757) tests, review comments, and CLA history ([6e5692e](https://github.com/GoogleCloudPlatform/evalbench/commit/6e5692e6abf52d2ff52e1da0112d2c898f21027e))
* **container:** harden Kubernetes Job backend and fix [#695](https://github.com/GoogleCloudPlatform/evalbench/issues/695) review follow ups ([a8ebcab](https://github.com/GoogleCloudPlatform/evalbench/commit/a8ebcab9e61adcc45440f4d1d81b7fcc95836026))
* **container:** harden Kubernetes Job backend and fix [#695](https://github.com/GoogleCloudPlatform/evalbench/issues/695) review follow-ups ([5d1b103](https://github.com/GoogleCloudPlatform/evalbench/commit/5d1b103c079549f231e033df26842893ede356c8))
* **databases:** add the database identity to the query cache key ([#735](https://github.com/GoogleCloudPlatform/evalbench/issues/735)) ([4743ea0](https://github.com/GoogleCloudPlatform/evalbench/commit/4743ea0e1ffd0f57bf269849968a4fe089404a4c))
* **datasets:** limit the variables that a dataset can read on the eval server ([#733](https://github.com/GoogleCloudPlatform/evalbench/issues/733)) ([21e9be9](https://github.com/GoogleCloudPlatform/evalbench/commit/21e9be91a1fc278d592f9274695acfc5cd456aa4))
* keep dataset file names inside their base directory ([#732](https://github.com/GoogleCloudPlatform/evalbench/issues/732)) ([4ebdaac](https://github.com/GoogleCloudPlatform/evalbench/commit/4ebdaac3e0b4df9fb399032749ba2b446c734d7e))
* **reporting:** remove secret values from the reported config ([#731](https://github.com/GoogleCloudPlatform/evalbench/issues/731)) ([2004cc6](https://github.com/GoogleCloudPlatform/evalbench/commit/2004cc6666cc06da82295f3aed765e1ae4c589e4))
* **reporting:** stream BigQuery rows instead of per-eval load jobs ([#729](https://github.com/GoogleCloudPlatform/evalbench/issues/729)) ([3198590](https://github.com/GoogleCloudPlatform/evalbench/commit/31985902ce500b43114307c6d0a7c354988947fb))
* **server:** send gRPC proxy requests to the session that owns them ([#736](https://github.com/GoogleCloudPlatform/evalbench/issues/736)) ([3ef62a8](https://github.com/GoogleCloudPlatform/evalbench/commit/3ef62a8a50b4568f9565d57ee8761ec9179d4e32))
* **tools:** connect fetch_url to the address that the check saw ([#740](https://github.com/GoogleCloudPlatform/evalbench/issues/740)) ([539c31d](https://github.com/GoogleCloudPlatform/evalbench/commit/539c31df372fb39302426e75f44fd4fe71b084b0))
* **viewer:** escape run data in the trends charts ([#742](https://github.com/GoogleCloudPlatform/evalbench/issues/742)) ([3cd0f32](https://github.com/GoogleCloudPlatform/evalbench/commit/3cd0f32128a48de1c57682fbc5420d06dc905e96))
* **viewer:** run AI comparison on click, cache results, and cap CSV size ([#741](https://github.com/GoogleCloudPlatform/evalbench/issues/741)) ([26e242f](https://github.com/GoogleCloudPlatform/evalbench/commit/26e242f37c5c7bd754313480e1630f4fe93ee61a))

## [1.22.0](https://github.com/GoogleCloudPlatform/evalbench/compare/v1.21.0...v1.22.0) (2026-11-23)


### Features

* **agent:** reset the sandbox home and work_dir between trials ([#709](https://github.com/GoogleCloudPlatform/evalbench/issues/709)) ([4234154](https://github.com/GoogleCloudPlatform/evalbench/commit/423415458f1c2e9ddebdafdfabd5014c5a60d781))
* **agent:** run num_trials trials of each scenario ([#700](https://github.com/GoogleCloudPlatform/evalbench/issues/700)) ([921c7a9](https://github.com/GoogleCloudPlatform/evalbench/commit/921c7a91453a860a1efa7a33ca78f0e4c4deac66))
* **container:** case runner, backend interface and cancellation for per-case containers ([5b76345](https://github.com/GoogleCloudPlatform/evalbench/commit/5b763451f2ede6bf88eb1ec72f7081d920becbc1))
* **container:** case spec, config schema and pool router for per-case containers ([9229969](https://github.com/GoogleCloudPlatform/evalbench/commit/92299699d55a38b54cd5d6a87c59ef3f9ff949f4))
* **container:** case spec, config schema and pool router for per-case containers ([67bb209](https://github.com/GoogleCloudPlatform/evalbench/commit/67bb2097782f670af861003260b3394314d97021))
* **container:** Kubernetes Job backend for per-case containers ([#695](https://github.com/GoogleCloudPlatform/evalbench/issues/695)) ([63f0cc1](https://github.com/GoogleCloudPlatform/evalbench/commit/63f0cc1083e30fc5a4ad998656d265f2bc009b31))
* **dataset_quality:** tell judges about success_criteria ([#685](https://github.com/GoogleCloudPlatform/evalbench/issues/685)) ([1523a53](https://github.com/GoogleCloudPlatform/evalbench/commit/1523a532ff8ed583339d08cae9880f1d7634620e))


### Bug Fixes

* **agent:** mark agent infrastructure and simulated-user errors as unscored ([#702](https://github.com/GoogleCloudPlatform/evalbench/issues/702)) ([f320ab7](https://github.com/GoogleCloudPlatform/evalbench/commit/f320ab73464d28bc430d7e0181c7978267a6c807))
* **agent:** report the correct summary when num_trials is above 1 ([#712](https://github.com/GoogleCloudPlatform/evalbench/issues/712)) ([18683e0](https://github.com/GoogleCloudPlatform/evalbench/commit/18683e03846ca1881acddc8b5ee478dc3a138776))
* **auth:** use Workload Identity instead of the GKE SA key ([#703](https://github.com/GoogleCloudPlatform/evalbench/issues/703)) ([1ff849f](https://github.com/GoogleCloudPlatform/evalbench/commit/1ff849f32f5ce0709ab95727ede2d8470865146a))
* **dataset_quality:** don't count withheld data as Incomplete Result ([926c9cf](https://github.com/GoogleCloudPlatform/evalbench/commit/926c9cf983d8aca64159c00e1ba8bafddefbdb61))
* **dataset_quality:** don't count withheld data as Incomplete Result ([1c40016](https://github.com/GoogleCloudPlatform/evalbench/commit/1c4001611ae3c31c07b370f695f0d080f178e7bf))
* **datasets:** split two records joined on one line in bat-interact ([de30f82](https://github.com/GoogleCloudPlatform/evalbench/commit/de30f82e1400c8e8ca5c6a5ea04b11a52604383a))
* **datasets:** split two records joined on one line in bat-interact ([ae1c85c](https://github.com/GoogleCloudPlatform/evalbench/commit/ae1c85c82078e69ffd2b097ce7c16eac1eb05d4a))
* **datasets:** verify the TLS certificate in the bird-interact download ([#723](https://github.com/GoogleCloudPlatform/evalbench/issues/723)) ([1769517](https://github.com/GoogleCloudPlatform/evalbench/commit/176951787cca551f55655a6e346ee0e822f491e0))
* **deps:** pin google-adk&gt;=2.14.0 to remediate CVE-2026-4810 ([#730](https://github.com/GoogleCloudPlatform/evalbench/issues/730)) ([a2258c8](https://github.com/GoogleCloudPlatform/evalbench/commit/a2258c808c6437d2cfefabac7692f01046e44c8a))
* **gemini_cli:** resume follow-up turns by session ID ([#699](https://github.com/GoogleCloudPlatform/evalbench/issues/699)) ([f7f909d](https://github.com/GoogleCloudPlatform/evalbench/commit/f7f909d25230ede68ef49aee602f288d7e70f766))
* **generators:** keep gcloud credentials off the shared session volume ([#724](https://github.com/GoogleCloudPlatform/evalbench/issues/724)) ([90a2926](https://github.com/GoogleCloudPlatform/evalbench/commit/90a2926bc9ae1151dc86afdc43b816e087e3f617))
* **gke:** add health probes and make the deploy single-pod safe ([0ce5185](https://github.com/GoogleCloudPlatform/evalbench/commit/0ce5185ca8f59090863547d55577511e4841a828))
* **reporting:** skip symlinks and special files in the GCS artifact zip ([#721](https://github.com/GoogleCloudPlatform/evalbench/issues/721)) ([77d30b8](https://github.com/GoogleCloudPlatform/evalbench/commit/77d30b85d3826835ea19426e5093da8f36376aaf))
* **scorers:** raise on malformed goal_completion judge replies ([#701](https://github.com/GoogleCloudPlatform/evalbench/issues/701)) ([b6023ba](https://github.com/GoogleCloudPlatform/evalbench/commit/b6023ba84f72ff717ec9f7efd2a19df373aaef76))
* **server:** bind the loopback interface for --localhost ([#722](https://github.com/GoogleCloudPlatform/evalbench/issues/722)) ([5684958](https://github.com/GoogleCloudPlatform/evalbench/commit/5684958f6242cb67ac76a395c48c4858ea10f2e1))
* **sessionmgr:** remove a symlinked session entry instead of walking it ([#708](https://github.com/GoogleCloudPlatform/evalbench/issues/708)) ([21f7a5c](https://github.com/GoogleCloudPlatform/evalbench/commit/21f7a5c46e31337223ebeb1df9adb88f5b2b6bee))
* **tools:** apply the fetch_url checks to redirect targets ([#728](https://github.com/GoogleCloudPlatform/evalbench/issues/728)) ([6ca77dc](https://github.com/GoogleCloudPlatform/evalbench/commit/6ca77dc05de03e34b5535efc2db34e9578239eae))
* **viewer:** accept only trusted model configs and run directories ([#720](https://github.com/GoogleCloudPlatform/evalbench/issues/720)) ([0a2a06e](https://github.com/GoogleCloudPlatform/evalbench/commit/0a2a06ed20c0d294766a21603465f3edf7851275))
* **viewer:** bound the prompt size of the AI comparison ([#725](https://github.com/GoogleCloudPlatform/evalbench/issues/725)) ([4167338](https://github.com/GoogleCloudPlatform/evalbench/commit/41673380e5e6b27a66ce95789a7483027586883d))
* **viewer:** turn off Mesop debug mode in production ([#726](https://github.com/GoogleCloudPlatform/evalbench/issues/726)) ([33afd41](https://github.com/GoogleCloudPlatform/evalbench/commit/33afd41926b2e474abf3c13005471581bb1f2971))

## [1.21.0](https://github.com/GoogleCloudPlatform/evalbench/compare/v1.20.0...v1.21.0) (2026-10-27)


### Features

* **scorers:** add optional success_criteria for goal_completion ([#675](https://github.com/GoogleCloudPlatform/evalbench/issues/675)) ([cfd952a](https://github.com/GoogleCloudPlatform/evalbench/commit/cfd952af0bacec531269824bf31766c4eaff6d45))
* **scorers:** award partial credit for goal_completion ([#626](https://github.com/GoogleCloudPlatform/evalbench/issues/626)) ([79e1ddf](https://github.com/GoogleCloudPlatform/evalbench/commit/79e1ddf1ebaafc2b83e2593a0438a3f0b0152d6a))
* **viewer:** show partial goal_completion ([#674](https://github.com/GoogleCloudPlatform/evalbench/issues/674)) ([fcd25a3](https://github.com/GoogleCloudPlatform/evalbench/commit/fcd25a351109086d877ec7ca6d681f780f80d332))


### Bug Fixes

* **release:** repair the release binaries and test them on PRs ([#684](https://github.com/GoogleCloudPlatform/evalbench/issues/684)) ([1047285](https://github.com/GoogleCloudPlatform/evalbench/commit/10472855c7b8dc3950f80da3a2d37d7ee99640c7))
* **scorers:** support unhashable cell values in SetMatcher and make_hashable ([a3b6f9e](https://github.com/GoogleCloudPlatform/evalbench/commit/a3b6f9e7d1cda0109dbc9ce8c8a3da30defd9ef7))

## [1.20.0](https://github.com/GoogleCloudPlatform/evalbench/compare/v1.19.0...v1.20.0) (2026-10-26)


### Features

* **models:** forward MCP OAuth scopes in claude_code and codex_cli generators ([421fe4c](https://github.com/GoogleCloudPlatform/evalbench/commit/421fe4c00a1e57fc5d4b01308dfd62aa41b69f4d))


### Bug Fixes

* **agy:** report and run the same agy version in local evals ([#666](https://github.com/GoogleCloudPlatform/evalbench/issues/666)) ([46004f0](https://github.com/GoogleCloudPlatform/evalbench/commit/46004f0cb809e7c93ec5337295647882f033aec3))
* **security:** confine session resource writes to the session directory ([#657](https://github.com/GoogleCloudPlatform/evalbench/issues/657)) ([20111a6](https://github.com/GoogleCloudPlatform/evalbench/commit/20111a6eed189d4b757e879eadb6daaa3f75f692))
* **security:** pass values to Python as data in Dataform scripts ([#672](https://github.com/GoogleCloudPlatform/evalbench/issues/672)) ([ffb2e26](https://github.com/GoogleCloudPlatform/evalbench/commit/ffb2e2653c2bf3d1d5be924ad20fdd1e64b0a46a))
* stop dropping result columns that share a name ([abe3d07](https://github.com/GoogleCloudPlatform/evalbench/commit/abe3d074d046d00657cbacfed4a52e0aa257d571))
* stop dropping result columns that share a name ([ff7265f](https://github.com/GoogleCloudPlatform/evalbench/commit/ff7265fc1e3a1bee78f330b32c0e59d557fbf52f))
* **viewer:** call list_run_directories via run_index ([aeba95c](https://github.com/GoogleCloudPlatform/evalbench/commit/aeba95cac7bea71ed1af1bf16ef50e9a6ac7d1bb))
* **viewer:** unstick trends precompute and stop accidental cache wipes ([3cc50c3](https://github.com/GoogleCloudPlatform/evalbench/commit/3cc50c36eafa25294dc559e94aae36f48cee50b6))
* **viewer:** unstick trends precompute and stop cache wipes ([a4ebf23](https://github.com/GoogleCloudPlatform/evalbench/commit/a4ebf2387ff41dc5114b45fdb0b09b3d9b8d1cb1))

## [1.19.0](https://github.com/GoogleCloudPlatform/evalbench/compare/v1.18.0...v1.19.0) (2026-10-09)


### Features

* **analytics_scorer:** refine documentation and improve data result handling ([710e0be](https://github.com/GoogleCloudPlatform/evalbench/commit/710e0be4baf439cd851de4f499b8c73017e5e1e3))
* **analytics_scorer:** update scoring logic and improve data result … ([ebd30cd](https://github.com/GoogleCloudPlatform/evalbench/commit/ebd30cddcaaf9bc70f2ba9402407ba15814436e3))
* **analytics_scorer:** update scoring logic and improve data result handling ([1ce1fc0](https://github.com/GoogleCloudPlatform/evalbench/commit/1ce1fc0c41084fc2f968dad8dfc05333d6e633ac))
* **mcp_readability:** decide what a run can reuse from its baseline ([f401b3d](https://github.com/GoogleCloudPlatform/evalbench/commit/f401b3ddef11c705365f57bfcc833e3a95c5f67f))
* **mcp_readability:** group style findings per tool ([dae668e](https://github.com/GoogleCloudPlatform/evalbench/commit/dae668e680c8ee940f1058de80bf10311f5accd5))
* **mcp_readability:** group style findings per tool ([c4541a3](https://github.com/GoogleCloudPlatform/evalbench/commit/c4541a369b7a8a7be00c8aa7933bcf0f0ca48c5e))
* **mcp_readability:** read back the previous daily judgement for an endpoint ([#615](https://github.com/GoogleCloudPlatform/evalbench/issues/615)) ([c151382](https://github.com/GoogleCloudPlatform/evalbench/commit/c1513822ed5b631a813b9d49b9bc566713dd5a93))
* **mcp_readability:** record the judge's inputs alongside the tool surface ([d445495](https://github.com/GoogleCloudPlatform/evalbench/commit/d4454959723d7aef87c7d38b142956c0b27c0d7a))
* **mcp_readability:** record the judge's inputs alongside the tool surface ([783e868](https://github.com/GoogleCloudPlatform/evalbench/commit/783e86813f0bd0abe075123d92e574fe4276f4cd))
* **mcp_readability:** record the tool surface each run was judged against ([7f62ce4](https://github.com/GoogleCloudPlatform/evalbench/commit/7f62ce41cee80472a36a0a43cde30584e1710a3a))
* **mcp_readability:** record the tool surface each run was judged against ([43d6bcf](https://github.com/GoogleCloudPlatform/evalbench/commit/43d6bcf665471068106f0e2041409a566ce4540d))
* **mcp_readability:** tag each run as daily or ad-hoc on the result row ([5fc047a](https://github.com/GoogleCloudPlatform/evalbench/commit/5fc047a460f890f05f6419b556bd32f00a57fd37))
* **mcp_readability:** tag each run as daily or ad-hoc on the result row ([fcbff75](https://github.com/GoogleCloudPlatform/evalbench/commit/fcbff7577c7a513278e8893f2c15e11c03da2227))
* **spi:** pluggable custom connector & generator SPI with boundary contract enforcement ([#625](https://github.com/GoogleCloudPlatform/evalbench/issues/625)) ([b6d00c0](https://github.com/GoogleCloudPlatform/evalbench/commit/b6d00c08e5a9871ea3b84e6ac029a4a2c5b5b7b9))
* **viewer:** add conversation page selector with pass/fail status indicators ([540df44](https://github.com/GoogleCloudPlatform/evalbench/commit/540df4469270548f66033b8199aadd2bf186f72b))
* **viewer:** add conversation page selector with pass/fail status indicators ([40a37a0](https://github.com/GoogleCloudPlatform/evalbench/commit/40a37a0e29af4a3782713dfb354b0917c3252771))


### Bug Fixes

* **agy:** authenticate from the metadata server when no ADC file exists ([#630](https://github.com/GoogleCloudPlatform/evalbench/issues/630)) ([224a5e3](https://github.com/GoogleCloudPlatform/evalbench/commit/224a5e361d29304150a7e4ea9805983b79585d64))
* **agy:** count skills activated by reading SKILL.md ([#617](https://github.com/GoogleCloudPlatform/evalbench/issues/617)) ([26ef32b](https://github.com/GoogleCloudPlatform/evalbench/commit/26ef32b34828360db13e8e38909311aca1779bd9))
* **agy:** register the cwd as a workspace, not just a declared work_dir ([#599](https://github.com/GoogleCloudPlatform/evalbench/issues/599)) ([40a338b](https://github.com/GoogleCloudPlatform/evalbench/commit/40a338b393fdeb7275c4037ed8cfe4a5fff05205))
* **agy:** resume by conversation ID and fail fast on auth errors ([#631](https://github.com/GoogleCloudPlatform/evalbench/issues/631)) ([5f97eef](https://github.com/GoogleCloudPlatform/evalbench/commit/5f97eefaa5fe3b957cd129462f0aa3a95585b5d9))
* **analytics_scorer:** remove unnecessary blank line in test file ([2564e4d](https://github.com/GoogleCloudPlatform/evalbench/commit/2564e4dba183e7128cc5e2d189826c0fba1576cb))
* **claude_code:** measure per-tool latency, which was always reported as 0 ([#601](https://github.com/GoogleCloudPlatform/evalbench/issues/601)) ([e6892c8](https://github.com/GoogleCloudPlatform/evalbench/commit/e6892c81b44f33173815d83ded6cec4b1070202e))
* **codex_cli:** keep captured stderr when the CLI times out ([#603](https://github.com/GoogleCloudPlatform/evalbench/issues/603)) ([7f7c200](https://github.com/GoogleCloudPlatform/evalbench/commit/7f7c200e5ccef6f0142dd73af663c34e8a2fa2b2))
* **evaluator:** make DB queue timeout configurable and dynamically scaled to prevent head-of-line blocking ([af5dc2a](https://github.com/GoogleCloudPlatform/evalbench/commit/af5dc2a15dcfb4d81e9fb9f84e0dcffad0879c3d))
* **evaluator:** make DB queue timeout configurable and dynamically scaled to prevent head-of-line blocking ([44086b2](https://github.com/GoogleCloudPlatform/evalbench/commit/44086b2ed0dc3371fa31fa2f037ae0bd571ab6ec))
* **query_data_api:** make REST token refresh thread-safe ([#633](https://github.com/GoogleCloudPlatform/evalbench/issues/633)) ([bfd4e47](https://github.com/GoogleCloudPlatform/evalbench/commit/bfd4e470c05b82de66c10b06e801407768c77aed))
* **security:** restrict sandbox allowlist to the geminidataanalytics service ([f5f6e40](https://github.com/GoogleCloudPlatform/evalbench/commit/f5f6e402ca9fabe36cb40880c84e352c8b8cb528))
* **security:** validate QueryData api_endpoint against Google API allowlist ([624070b](https://github.com/GoogleCloudPlatform/evalbench/commit/624070be2bb634fc50bd089a319c4ce5ceb3ab9a))
* **spi:** fallback to os.getcwd() in load_custom_class for isolated uvx environments ([ffa2ee0](https://github.com/GoogleCloudPlatform/evalbench/commit/ffa2ee007da9650d11ffad6315e95f3f045aaa9a))
* **spi:** fallback to os.getcwd() in load_custom_class for isolated uvx environments ([a400324](https://github.com/GoogleCloudPlatform/evalbench/commit/a40032406b906ee43b246956dc8540c65526077c))
* **viewer:** address review feedback for conversation page selector ([db194a8](https://github.com/GoogleCloudPlatform/evalbench/commit/db194a876251603b23b97b67843f30b9dbd14a66))
* **viewer:** guard mesop import for core pytest CI environment ([6d43815](https://github.com/GoogleCloudPlatform/evalbench/commit/6d4381549c683a82b18b88b78177441ab0ff59a0))
* **viewer:** specify UTC timezone in dataset quality last run column ([#602](https://github.com/GoogleCloudPlatform/evalbench/issues/602)) ([b6aeb3c](https://github.com/GoogleCloudPlatform/evalbench/commit/b6aeb3cd3363785106b109412b8c1085314080dd))

## [1.18.0](https://github.com/GoogleCloudPlatform/evalbench/compare/v1.17.0...v1.18.0) (2026-09-08)


### Features

* **reporting:** align delegated reporter protocol with ReportingContext and multi-type dispatch ([7d973b9](https://github.com/GoogleCloudPlatform/evalbench/commit/7d973b9c2d1ec39f74fee2ade836d205996ccd83))
* **scorers:** align remote delegated scorer signatures with native comparators ([fde9cbe](https://github.com/GoogleCloudPlatform/evalbench/commit/fde9cbe1ba74e2ee6f2579a38c3b5dcdbac55e81))


### Bug Fixes

* **mp:** release stage thread pools so evaluate() stops leaking workers ([55b9c7e](https://github.com/GoogleCloudPlatform/evalbench/commit/55b9c7e0f45b502fa1dd9de74080d13651b61cde))

## [1.17.0](https://github.com/GoogleCloudPlatform/evalbench/compare/v1.16.0...v1.17.0) (2026-09-04)


### Features

* **agentic_reverse_proxy:** canonicalize MCP tools and enhance skill extraction ([e8721c6](https://github.com/GoogleCloudPlatform/evalbench/commit/e8721c699e93c248619cbea267683ab6666e5cb8))
* **agent:** introduce generalized reverse proxy bidirectional streaming evaluation ([d623c85](https://github.com/GoogleCloudPlatform/evalbench/commit/d623c85dc4a0ad05367a905190ed25ae786531a9))


### Bug Fixes

* **agentic_reverse_proxy:** accept timeout_seconds in safe_generate ([0f504b4](https://github.com/GoogleCloudPlatform/evalbench/commit/0f504b4bac3cb9ec790e355e60f425e15cef61a3))
* **eval_service:** ensure evalproto directory is in sys.path for proto imports ([ed1d249](https://github.com/GoogleCloudPlatform/evalbench/commit/ed1d249a8f14ce18b97f42b671746f40fc1d265e))
* **packaging:** track evalproto stubs and lazily import gRPC generators ([#589](https://github.com/GoogleCloudPlatform/evalbench/issues/589)) ([3f4b1eb](https://github.com/GoogleCloudPlatform/evalbench/commit/3f4b1eb8f24b4035efea03ec1957d0eb47d84305))
* **service:** add generator and stream guards with error propagation to AgentInteract ([2c6a0f3](https://github.com/GoogleCloudPlatform/evalbench/commit/2c6a0f37e55ac649ba55dec36c8e787e9adeecde))
* **test:** clean up SessionManager sessions in asyncTearDown ([653cf9b](https://github.com/GoogleCloudPlatform/evalbench/commit/653cf9b7b9520b54e508aad6b5f1d7c58c1b0478))
* **test:** consume sender task via asyncio.gather in integration test ([dc73810](https://github.com/GoogleCloudPlatform/evalbench/commit/dc73810779725c88ed6eb77b5ce5fe71f2c2c921))

## [1.16.0](https://github.com/GoogleCloudPlatform/evalbench/compare/v1.15.0...v1.16.0) (2026-09-01)


### Features

* Add support for eval case level timeouts ([7d11688](https://github.com/GoogleCloudPlatform/evalbench/commit/7d11688c8bfa49e98e62e096a1d7ad73b6157bc0))
* Add support for eval case level timeouts ([d04e130](https://github.com/GoogleCloudPlatform/evalbench/commit/d04e130b4815daa1de354d21ee1cbbd61abe5664))
* **analytics-scorer:** add AnalyticsScorer implementation and update… ([#578](https://github.com/GoogleCloudPlatform/evalbench/issues/578)) ([249191c](https://github.com/GoogleCloudPlatform/evalbench/commit/249191cf542a45c554bd4492f8fe0a2d931e16a1))
* **dataset-quality:** count skills in trajectory coverage ([#568](https://github.com/GoogleCloudPlatform/evalbench/issues/568)) ([2768d7c](https://github.com/GoogleCloudPlatform/evalbench/commit/2768d7c41f3d7634ada08b56d218a7bc88c26e89))
* **evalbench:** add native Agent Runtime generator support and deployment guide ([f022fea](https://github.com/GoogleCloudPlatform/evalbench/commit/f022fea5a930d3c8f5d7592e612e25e296d5cfe1))
* normalize namespaced skill names in SkillsTrajectoryMatcher ([1480f53](https://github.com/GoogleCloudPlatform/evalbench/commit/1480f5334a6f84b654927c5a2d5d9673bc552655))
* normalize namespaced skill names in SkillsTrajectoryMatcher ([1e4d549](https://github.com/GoogleCloudPlatform/evalbench/commit/1e4d549f673e02c7468b033c4bc7d08203967d88))
* **query_data_api:** capture pipeline_debug_info in eval reports via REST ([7135ce0](https://github.com/GoogleCloudPlatform/evalbench/commit/7135ce09d1e5053b11a2f80f9d228737c69768c8))
* **query_data_api:** capture pipeline_debug_info in eval reports via REST ([beeae53](https://github.com/GoogleCloudPlatform/evalbench/commit/beeae53c2dee653e65fc7788b3b3faf4abe4146d))
* **scorers:** pass config dictionary and runtime kwargs to pythonscorer script input ([ba0136e](https://github.com/GoogleCloudPlatform/evalbench/commit/ba0136ea24bf21d8e916b4f809e6bd1872964635))
* support generated and default columns in Spanner database driver ([cc70805](https://github.com/GoogleCloudPlatform/evalbench/commit/cc708051392d0c803681a0861e0f28f44ca19ff9))


### Bug Fixes

* **agy:** register work_dir as an agy workspace via --add-dir ([#585](https://github.com/GoogleCloudPlatform/evalbench/issues/585)) ([ac855ee](https://github.com/GoogleCloudPlatform/evalbench/commit/ac855ee327fc29f4647b08d80e492120a83d0f25))
* attache session id header so to address unstable caching ([9fe2010](https://github.com/GoogleCloudPlatform/evalbench/commit/9fe20102e794e66498eac41fc18632411f5f6bff))
* attache session id header so to address unstable caching ([827e004](https://github.com/GoogleCloudPlatform/evalbench/commit/827e004c4d2112670faa9db668c54972232db30b))
* **examples:** fix Jupyter Notebook JSON schema validation errors and update title ([5e6d03d](https://github.com/GoogleCloudPlatform/evalbench/commit/5e6d03d49762c21d5fa6e200f4b0c2afc7ac68ed))
* **examples:** update notebook title and repair schema validation errors ([0f962c1](https://github.com/GoogleCloudPlatform/evalbench/commit/0f962c1ba35a32767f101ccf1f64a8bb8b575f93))
* **mcp:** trust configured MCP server URL directly and unwrap taskgroup errors ([#583](https://github.com/GoogleCloudPlatform/evalbench/issues/583)) ([f38b38a](https://github.com/GoogleCloudPlatform/evalbench/commit/f38b38a385181930a860a0c441c121bc301f8898))
* Replace Spanner column slicing with explicit synthetic column exclusion ([abe01c9](https://github.com/GoogleCloudPlatform/evalbench/commit/abe01c9d25187550eeef77e15c118e6c934137b5))

## [1.15.0](https://github.com/GoogleCloudPlatform/evalbench/compare/v1.14.0...v1.15.0) (2026-08-11)


### Features

* add Dataset Quality tab with automated precompute caching & UI support ([#531](https://github.com/GoogleCloudPlatform/evalbench/issues/531)) ([0e1d2d4](https://github.com/GoogleCloudPlatform/evalbench/commit/0e1d2d47b6c6897b8b31a507e48a0d2993a6d54e))
* add dataset-quality scoring framework for CUJ datasets ([#508](https://github.com/GoogleCloudPlatform/evalbench/issues/508)) ([6a81e49](https://github.com/GoogleCloudPlatform/evalbench/commit/6a81e491d2cf3361ef55ece81768f811a9dad76b))
* **scorers:** add NamedScorer wrapper to support custom scorer names ([2ef0201](https://github.com/GoogleCloudPlatform/evalbench/commit/2ef02019cb823a07df42d3ad46fcecb5baec2232))
* **scorers:** add NamedScorer wrapper to support custom scorer names ([dfeff2d](https://github.com/GoogleCloudPlatform/evalbench/commit/dfeff2d39042ab872e351ba285c944f45f345f2a))


### Bug Fixes

* **analyzer:** aggregate binary_rubric_scorer results by matching comparator prefix ([3ba7800](https://github.com/GoogleCloudPlatform/evalbench/commit/3ba7800de023998bc2722bac121f4f01a9144665))
* **analyzer:** aggregate binary_rubric_scorer results by matching comparator prefix ([10c3e45](https://github.com/GoogleCloudPlatform/evalbench/commit/10c3e45edc8fcd35474a1954d06eacf6150c81be))
* **codex_cli:** resolve rpc_id_var for per-session fake_home isolation in eval_server ([605255a](https://github.com/GoogleCloudPlatform/evalbench/commit/605255adc10a8e788f4e0870d663b5a6bb9e3028))
* **codex_cli:** resolve rpc_id_var for session isolation in eval_server ([42ebc73](https://github.com/GoogleCloudPlatform/evalbench/commit/42ebc73e6e7e1379032cbc9de965b2b7d4944236))
* **deps:** pin mcp&gt;=1.8,&lt;2 ([b1ecd5b](https://github.com/GoogleCloudPlatform/evalbench/commit/b1ecd5b68a7c851641cc31f6681e12c813a0df8a))
* **deps:** pin mcp&gt;=1.8,&lt;2 ([4d93311](https://github.com/GoogleCloudPlatform/evalbench/commit/4d93311d0d3990007834ebc428074d6274f07f4b))
* **evaluator:** return 5-tuple in CortadoOrchestrator.process() to match Orchestrator contract ([438597e](https://github.com/GoogleCloudPlatform/evalbench/commit/438597e27f852424f5b71f2e6d1a0d4250f6fbdd))
* **evaluator:** return 5-tuple in CortadoOrchestrator.process() to match Orchestrator contract ([9f6971f](https://github.com/GoogleCloudPlatform/evalbench/commit/9f6971ff7e34b15d5295bfb999e23c6d43160b57))
* **mcp:** correct skip warning to name both httpUrl and url ([c36dfb4](https://github.com/GoogleCloudPlatform/evalbench/commit/c36dfb4da3f5e6c5388926a342e7540311b6bd05))
* reorder precompute tasks to ensure dataset quality runs before trends to prevent execution starvation ([#548](https://github.com/GoogleCloudPlatform/evalbench/issues/548)) ([ee86597](https://github.com/GoogleCloudPlatform/evalbench/commit/ee86597f586822d519b05ff6ba0423ba3550838c))
* **viewer:** bound the scores.csv render in the summarizer prompt ([7beeaed](https://github.com/GoogleCloudPlatform/evalbench/commit/7beeaed00dde498c121e2b2b8d1970b5f8a729d8))
* **viewer:** checkpoint trends precompute so a killed pass keeps its work ([6b1f4cb](https://github.com/GoogleCloudPlatform/evalbench/commit/6b1f4cbd1d772801794a4b746e4f758fdbccfde2))

## [1.14.0](https://github.com/GoogleCloudPlatform/evalbench/compare/v1.13.0...v1.14.0) (2026-07-25)


### Features

* allow customization of BigQuery dataset name via run configuration ([daa0426](https://github.com/GoogleCloudPlatform/evalbench/commit/daa0426b621f78d8d35527f4f5e213faa243c2d0))
* **dea:** add autopush option to model_env and update documentation ([2bd5538](https://github.com/GoogleCloudPlatform/evalbench/commit/2bd5538b0d7377cedf0537e28eb4895f2d837709))
* **dea:** add autopush option to model_env and update documentation ([143bd7a](https://github.com/GoogleCloudPlatform/evalbench/commit/143bd7aa0a4849228d1146e55303a7163ad853a7))
* make BigQuery dataset name configurable via reporting.table_name ([ee85f96](https://github.com/GoogleCloudPlatform/evalbench/commit/ee85f968627dc312a720a3547d9236c2d1033b7b))

## [1.13.0](https://github.com/GoogleCloudPlatform/evalbench/compare/v1.12.1...v1.13.0) (2026-07-24)


### Features

* **mcp_readability:** move style judge to gemini-3.1-pro with truncation handling ([b4665f3](https://github.com/GoogleCloudPlatform/evalbench/commit/b4665f3d702e31198e8f511358415b92c04260cb))

## [1.12.1](https://github.com/GoogleCloudPlatform/evalbench/compare/v1.12.0...v1.12.1) (2026-07-23)


### Bug Fixes

* add type checking to stream event parsing to safely handle non-dict payloads ([1003e08](https://github.com/GoogleCloudPlatform/evalbench/commit/1003e085fddc8a577108e96b5a1012c68048b283))
* skip non-object lines in agy stream and report model errors based on result status ([e3ac999](https://github.com/GoogleCloudPlatform/evalbench/commit/e3ac99998a769c65b8248133dce0812df60d1ca3))

## [1.12.0](https://github.com/GoogleCloudPlatform/evalbench/compare/v1.11.0...v1.12.0) (2026-07-22)


### Features

* **query_data_api:** add option to use REST API fallback for unreleased proto fields ([#503](https://github.com/GoogleCloudPlatform/evalbench/issues/503)) ([b29d37f](https://github.com/GoogleCloudPlatform/evalbench/commit/b29d37f81ea34704923b0358ea4a6c0fa072ce20))

## [1.11.0](https://github.com/GoogleCloudPlatform/evalbench/compare/v1.10.0...v1.11.0) (2026-07-21)


### Features

* **dea:** parameterize url_agent_name and agent_type_uri options ([#497](https://github.com/GoogleCloudPlatform/evalbench/issues/497)) ([30a065f](https://github.com/GoogleCloudPlatform/evalbench/commit/30a065f3ca2005c6a0d7dbecfe639cbe811534cb))
* **mcp_readability:** human-readable LLM feedback without score, with waivers ([c49f45f](https://github.com/GoogleCloudPlatform/evalbench/commit/c49f45f5dcc83f71818e5e8e3780083538e788b9))
* **mcp_readability:** human-readable LLM feedback without score, with waivers ([ffa4d1f](https://github.com/GoogleCloudPlatform/evalbench/commit/ffa4d1f720142f50884a77e68505bafd8c8277dd))

## [1.10.0](https://github.com/GoogleCloudPlatform/evalbench/compare/v1.9.0...v1.10.0) (2026-07-13)


### Features

* add 300-second timeout to QueryData API calls to prevent indefinite blocking ([76c7ca4](https://github.com/GoogleCloudPlatform/evalbench/commit/76c7ca4f4a7e0c56b280e855d791f7a823c06993))
* Add ability to filter to specific json scenario/examples ([#453](https://github.com/GoogleCloudPlatform/evalbench/issues/453)) ([7c99d3d](https://github.com/GoogleCloudPlatform/evalbench/commit/7c99d3dc4f5b2f647de6aeab37ec62918103708f))
* Add hybrid evaluation Python notebook ([#487](https://github.com/GoogleCloudPlatform/evalbench/issues/487)) ([ace0149](https://github.com/GoogleCloudPlatform/evalbench/commit/ace01490753ea35710a32dee0a8d557c6f7fe409))
* **dea:** adjust conversation turns and plan for programmatic scenarios ([#479](https://github.com/GoogleCloudPlatform/evalbench/issues/479)) ([7434a91](https://github.com/GoogleCloudPlatform/evalbench/commit/7434a91bd7a5a2b2403b123b8697c45277fc9563))
* **dea:** adjust conversation turns and plan for programmatic scenarios ([#479](https://github.com/GoogleCloudPlatform/evalbench/issues/479)) ([85b90ec](https://github.com/GoogleCloudPlatform/evalbench/commit/85b90ec384e437b1826b0f851cad2036da5d4caf))
* **dea:** implement GCS archival for DataEngineeringAgent ([#476](https://github.com/GoogleCloudPlatform/evalbench/issues/476)) ([5e36350](https://github.com/GoogleCloudPlatform/evalbench/commit/5e36350fadacef0c207a792d031c8df0479fe4b5))
* **dea:** implement GCS archival for DataEngineeringAgent ([#476](https://github.com/GoogleCloudPlatform/evalbench/issues/476)) ([89c24e4](https://github.com/GoogleCloudPlatform/evalbench/commit/89c24e4affe8a74c73c203abef3c115b7dcba38c))
* **dea:** support dynamic workspace environment files mapping and injection ([#491](https://github.com/GoogleCloudPlatform/evalbench/issues/491)) ([a409608](https://github.com/GoogleCloudPlatform/evalbench/commit/a409608a7d7b7726f9762c3a7d78708692bd2bbe))
* **dea:** support dynamic workspace lifecycle and parameter passing in evaluator, generator, and scorers ([#474](https://github.com/GoogleCloudPlatform/evalbench/issues/474)) ([b5e97f0](https://github.com/GoogleCloudPlatform/evalbench/commit/b5e97f0e40eae55ea4b33e053f03c9c3cc041be8))
* **dea:** support dynamic workspace lifecycle and parameter passing in evaluator, generator, and scorers ([#474](https://github.com/GoogleCloudPlatform/evalbench/issues/474)) ([94b63ae](https://github.com/GoogleCloudPlatform/evalbench/commit/94b63aed03d70a07de0eed794c6c043bfb761140))
* **dea:** support static workspaces (Mode 2) and update README ([#486](https://github.com/GoogleCloudPlatform/evalbench/issues/486)) ([39cb2b8](https://github.com/GoogleCloudPlatform/evalbench/commit/39cb2b8bdf87abe64c37ff634d01de6c932feb45))
* **mcp-readability:** add MCP tool man-page formatter ([620cc0b](https://github.com/GoogleCloudPlatform/evalbench/commit/620cc0b62e81204d4b9f72d9b801b104c369b158))
* **mcp-readability:** add MCP tool man-page formatter ([3e4c16e](https://github.com/GoogleCloudPlatform/evalbench/commit/3e4c16eafecd0752ed21c31e404384f7fd37b1c0))
* **mcp-readability:** add McpToolsGenerator with pluggable tools_source ([66b67d5](https://github.com/GoogleCloudPlatform/evalbench/commit/66b67d566bd1131907368f180836f0bd309a3ad3))
* **mcp-readability:** add sample run config, endpoints, style guide, exceptions ([a21ec5e](https://github.com/GoogleCloudPlatform/evalbench/commit/a21ec5ed49055617fdd624c7b00da698f2a6de41))
* **mcp-readability:** compliance orchestrator, LLM judge, and metrics scorer ([52ffade](https://github.com/GoogleCloudPlatform/evalbench/commit/52ffade7567373a0781cf2c841a4fd96e1ee5bb5))
* **mcp-readability:** compliance orchestrator, LLM judge, and metrics scorer ([fefb034](https://github.com/GoogleCloudPlatform/evalbench/commit/fefb0341314e6a28237d67133d4d6de60cc3cb12))
* **mcp-readability:** compliance orchestrator, LLM judge, and metrics scorer ([222fd49](https://github.com/GoogleCloudPlatform/evalbench/commit/222fd4933abde6cbc81bbc7e5f1bf7737ef0e505))
* natively copy declared env_files to agent sandbox ([#434](https://github.com/GoogleCloudPlatform/evalbench/issues/434)) ([db4e5b8](https://github.com/GoogleCloudPlatform/evalbench/commit/db4e5b8e6883b38831b3359aba0227a316dae94c))
* **query_data_api:** support api_endpoint override in model config ([#480](https://github.com/GoogleCloudPlatform/evalbench/issues/480)) ([3f1868c](https://github.com/GoogleCloudPlatform/evalbench/commit/3f1868cc1983b41d4a61ae9c49c29ebf267f30b2))
* **query_data_api:** support api_endpoint override in model config ([#480](https://github.com/GoogleCloudPlatform/evalbench/issues/480)) ([0d59e90](https://github.com/GoogleCloudPlatform/evalbench/commit/0d59e90632c83a2976dd22ce5edcd31b41d92da9))
* Support cross-database evaluation with SQLite ground truth ([#465](https://github.com/GoogleCloudPlatform/evalbench/issues/465)) ([e71692c](https://github.com/GoogleCloudPlatform/evalbench/commit/e71692c3ec32e4fca62f937c331d82b05b491f72))
* Support cross-database evaluation with SQLite ground truth ([#465](https://github.com/GoogleCloudPlatform/evalbench/issues/465)) ([3cb207b](https://github.com/GoogleCloudPlatform/evalbench/commit/3cb207b83084547887d7a96dc553d26172e425c5))
* **util:** add DataformHelper utility for managing cloud sandboxes and mock-based unit tests ([#458](https://github.com/GoogleCloudPlatform/evalbench/issues/458)) ([aa1642a](https://github.com/GoogleCloudPlatform/evalbench/commit/aa1642ab51ef960f7035fb4f39060961950f66af))
* **util:** update DataformHelper utility with high-level workspace lifecycle methods ([#466](https://github.com/GoogleCloudPlatform/evalbench/issues/466)) ([9a75a7a](https://github.com/GoogleCloudPlatform/evalbench/commit/9a75a7ab9a7d1651bc094ed933925c7fcb6c8ffb))


### Bug Fixes

* add timeout to data agent request in querydata generator ([a8b148e](https://github.com/GoogleCloudPlatform/evalbench/commit/a8b148e2397383bac94285f3c5ca6648ec18df1c))
* add timeout to data agent request in querydata generator ([9573c14](https://github.com/GoogleCloudPlatform/evalbench/commit/9573c146a4eb3be73b0a49cd087d0b26163a6259))
* **agy_cli:** drop unsupported -- delimiter from plugin install ([4f55589](https://github.com/GoogleCloudPlatform/evalbench/commit/4f55589d16467f9dfb1b64b57c3f06a6611bdde2))
* **agy_cli:** drop unsupported -- delimiter from plugin install ([87f0945](https://github.com/GoogleCloudPlatform/evalbench/commit/87f094510830b063e2e9fea05360f9f4f8431042))
* **dataform:** synchronize GCP project env vars in dataform scorer ([a15a54f](https://github.com/GoogleCloudPlatform/evalbench/commit/a15a54f0a593a6e3cb9c25493a0b86acc62eb554))
* **dataform:** synchronize GCP project env vars in dataform scorer ([de7dc22](https://github.com/GoogleCloudPlatform/evalbench/commit/de7dc225508360dc01f0b6e3171fe12addeb4704))
* **dataform:** synchronize GCP project env vars in dataform scorer ([be31ac6](https://github.com/GoogleCloudPlatform/evalbench/commit/be31ac6dffea917ce0abe5f6ad0d44a74be454b6))
* **dataset:** load all knowledge-base entries, not just the last line ([b8b96c8](https://github.com/GoogleCloudPlatform/evalbench/commit/b8b96c8db96c820f81ea81e8c21fae151f00b046))
* **dataset:** load all knowledge-base entries, not just the last line ([63441ce](https://github.com/GoogleCloudPlatform/evalbench/commit/63441ce5fde578055fd19afc6a6972908e70d445))
* **dea:** accumulate all agent text parts and increase timeout ([#456](https://github.com/GoogleCloudPlatform/evalbench/issues/456)) ([cf3f758](https://github.com/GoogleCloudPlatform/evalbench/commit/cf3f7584ec3ec16698167ad312deac54d65a89df))
* **deps:** add mcp to pyproject.toml dependencies ([62c7436](https://github.com/GoogleCloudPlatform/evalbench/commit/62c7436274ae3aac31e8ebdacbf8798f7f256ca1))
* **deps:** add mcp to pyproject.toml dependencies ([5928137](https://github.com/GoogleCloudPlatform/evalbench/commit/5928137ae972dda50f3fe69c748547fe28d320f9))
* **interact:** count total_db_len so DB-setup progress isn't always zero ([#446](https://github.com/GoogleCloudPlatform/evalbench/issues/446)) ([0d66535](https://github.com/GoogleCloudPlatform/evalbench/commit/0d66535eaa20e9b88fded96e0d498b4f9d68cb7e))
* log metadata reflection failures instead of swallowing them ([cce4eb2](https://github.com/GoogleCloudPlatform/evalbench/commit/cce4eb20dc4b61497cac720b7b7bfed3ff16eb05))
* log metadata reflection failures instead of swallowing them ([fa3c508](https://github.com/GoogleCloudPlatform/evalbench/commit/fa3c5086fb976310dbfea9e5ece1fc4d6f5b6bad))
* **make:** eliminate container name race in container/shell targets ([#449](https://github.com/GoogleCloudPlatform/evalbench/issues/449)) ([8f1803d](https://github.com/GoogleCloudPlatform/evalbench/commit/8f1803d53ed214a9976ce7697d3fd9098a07ecda))
* re-raise 404 as bare HTTPError instead of ResourceExhaustedError ([3307570](https://github.com/GoogleCloudPlatform/evalbench/commit/330757065d1c23d670b6668ae5224a25cf45c6df))
* re-raise 404 errors in querydata generate_internal ([7a2bf1f](https://github.com/GoogleCloudPlatform/evalbench/commit/7a2bf1f246de36bc6ae5d88734b6108ca18a90b5))
* re-raise 404 errors in querydata generate_internal ([b7f7b30](https://github.com/GoogleCloudPlatform/evalbench/commit/b7f7b304521d2363f0bbc5622327efca2984a713))
* **reporting:** Add retry logic and configurable chunk size for BigQuery writes ([6b5f0a6](https://github.com/GoogleCloudPlatform/evalbench/commit/6b5f0a63ceafe713a4034cd80ad23244a517d5e4))
* **reporting:** Add retry logic and configurable chunk size for BigQuery writes ([8774d02](https://github.com/GoogleCloudPlatform/evalbench/commit/8774d02db9391306144f9845e8bdb741fe561b25))
* restrict unpickling of cached results to safe types ([#439](https://github.com/GoogleCloudPlatform/evalbench/issues/439)) ([067dfe3](https://github.com/GoogleCloudPlatform/evalbench/commit/067dfe39fdb2f8d47d6de2ff787d433d28c6edaa))
* **scorers:** correct digit regex in behavioral metrics scorer ([78ecdfc](https://github.com/GoogleCloudPlatform/evalbench/commit/78ecdfc67cd0c88ac394d3eb41be57bce8b08b27))
* **scorers:** correct digit regex in behavioral metrics scorer ([c8d82ea](https://github.com/GoogleCloudPlatform/evalbench/commit/c8d82ea2e784f87273135532855cf2b2f2352463))
* tight copy of claude settings from local environment ([#467](https://github.com/GoogleCloudPlatform/evalbench/issues/467)) ([474a9be](https://github.com/GoogleCloudPlatform/evalbench/commit/474a9beebb42c26223951d25a1435202fb47c5ca))

## [1.9.0](https://github.com/GoogleCloudPlatform/evalbench/compare/v1.8.0...v1.9.0) (2026-06-11)


### Features

* add AgyCliGenerator support to evaluator and models, including test suite and configuration datasets ([9e6d71f](https://github.com/GoogleCloudPlatform/evalbench/commit/9e6d71fb88fd652acb3d1e1ff2109b8a7e92f3bc))
* add AgyCliGenerator support to evaluator and models, including test suite and configuration datasets ([9e6d71f](https://github.com/GoogleCloudPlatform/evalbench/commit/9e6d71fb88fd652acb3d1e1ff2109b8a7e92f3bc))
* add Antigravity agent tab and update CLI version retrieval logic ([fe1a0ae](https://github.com/GoogleCloudPlatform/evalbench/commit/fe1a0ae2415a87bd090d18c0cde5548030c9e439))
* add Antigravity agent tab and update CLI version retrieval logic ([147680b](https://github.com/GoogleCloudPlatform/evalbench/commit/147680b34e375aa9c2d33e7cf6a8d1e197ce0553))
* **dea:** support YAML-only configuration and penguins dataset for DEA conversational evaluation ([#410](https://github.com/GoogleCloudPlatform/evalbench/issues/410)) ([2e37c1c](https://github.com/GoogleCloudPlatform/evalbench/commit/2e37c1ca804fe51a21d824892c9c6dd67821c406))
* recover resolved model label from agy cli logs for statistics bucket tagging ([ee7635f](https://github.com/GoogleCloudPlatform/evalbench/commit/ee7635f8d6f89647cef9bc66b79f637c83c30b2d))
* update MCP config translation to support both serverUrl and url fields in agy cli ([685b1b2](https://github.com/GoogleCloudPlatform/evalbench/commit/685b1b2c6b2699a6b87749e03a55b60e0ff0d7ed))


### Bug Fixes

* **dea:** resolve concurrency deadlock in GcpAdcCredentialService ([#422](https://github.com/GoogleCloudPlatform/evalbench/issues/422)) ([6619ae5](https://github.com/GoogleCloudPlatform/evalbench/commit/6619ae50d18c5a2d096ad4c2293dd9502683dcda))
* pin pyopenssl&lt;26.2 to avoid google-auth mTLS regression ([#424](https://github.com/GoogleCloudPlatform/evalbench/issues/424)) ([c8916ae](https://github.com/GoogleCloudPlatform/evalbench/commit/c8916aeac729d2cf5da81838001195ec04a05d2a))
* update error message to list supported AgentCliGenerator subclasses ([dfe1e8e](https://github.com/GoogleCloudPlatform/evalbench/commit/dfe1e8e27063208f710666f3634624050a527813))
* update generator key path in trends data mapping to model_config.generator ([3739f9d](https://github.com/GoogleCloudPlatform/evalbench/commit/3739f9dd3dd7d5f8b5038f8b51b2bceb396e7a06))

## [1.8.0](https://github.com/GoogleCloudPlatform/evalbench/compare/v1.7.1...v1.8.0) (2026-06-03)


### Features

* add Codex to agent filters in viewer ([a2be23c](https://github.com/GoogleCloudPlatform/evalbench/commit/a2be23caccb27a66d7a638063fc086445771a80b))
* add Codex to agent filters in viewer ([#387](https://github.com/GoogleCloudPlatform/evalbench/issues/387)) ([2ac6c1f](https://github.com/GoogleCloudPlatform/evalbench/commit/2ac6c1f7cb493e919c97520736e34ad59ba61d3f))
* add filter_native_tools option to trajectory_matcher to optionally ignore native harness tools during scoring ([2c34d94](https://github.com/GoogleCloudPlatform/evalbench/commit/2c34d94e13d71b2e491009f4858108388ea040de))
* add packaged console script entrypoint to support `uvx` execution ([#385](https://github.com/GoogleCloudPlatform/evalbench/issues/385)) ([8ea07f8](https://github.com/GoogleCloudPlatform/evalbench/commit/8ea07f80fa8b58184b8677480dc886470c1e0662))
* **dea:** define EvalDeaRequest input model for conversational evaluations ([#407](https://github.com/GoogleCloudPlatform/evalbench/issues/407)) ([04b91cf](https://github.com/GoogleCloudPlatform/evalbench/commit/04b91cfafa9c049122b5530e89f790572f479058))
* opt-in function-calling for the Gemini SDK judge ([#409](https://github.com/GoogleCloudPlatform/evalbench/issues/409)) ([d97f511](https://github.com/GoogleCloudPlatform/evalbench/commit/d97f511770941c7cf1acf975ec38b52b5030f51b))
* Rename package to google-evalbench and decouple viewer dependencies ([#390](https://github.com/GoogleCloudPlatform/evalbench/issues/390)) ([0d75811](https://github.com/GoogleCloudPlatform/evalbench/commit/0d758112ae9f6618a7c8058f032f44a440a381f8))
* **scorers:** filter native tools in trajectory_matcher with opt-out flag ([2c1ab58](https://github.com/GoogleCloudPlatform/evalbench/commit/2c1ab58dee8e52ebdc8b39751032ca6ade0000d2))
* stabilize Cloud Run deployment and polish standalone CLI UX ([#389](https://github.com/GoogleCloudPlatform/evalbench/issues/389)) ([4720eef](https://github.com/GoogleCloudPlatform/evalbench/commit/4720eefbebed97d9f21a01a6d4541d77267b443c))
* support work_dir for claude code eval ([#403](https://github.com/GoogleCloudPlatform/evalbench/issues/403)) ([179e0d3](https://github.com/GoogleCloudPlatform/evalbench/commit/179e0d3f41584112e686675b68ee37a52bea3492))


### Bug Fixes

* add --no-sync flag to runtime uv run commands to prevent PyPI timeouts ([#392](https://github.com/GoogleCloudPlatform/evalbench/issues/392)) ([0c4783c](https://github.com/GoogleCloudPlatform/evalbench/commit/0c4783c2ca3d1c6a62d844faf9f359119c9dd6f1))
* allow-list files in fake home directory for Gemini CLI ([#395](https://github.com/GoogleCloudPlatform/evalbench/issues/395)) ([734bc2a](https://github.com/GoogleCloudPlatform/evalbench/commit/734bc2a154a264e4066d4e826d51c44bcbc1c603))
* fix Mesop event routing bug in trends dropdown ([023d150](https://github.com/GoogleCloudPlatform/evalbench/commit/023d1505a73e77835f75746dfc5624a921ce2832))
* **gemini-cli:** support 'name' parameter key in skill extraction ([#378](https://github.com/GoogleCloudPlatform/evalbench/issues/378)) ([62400da](https://github.com/GoogleCloudPlatform/evalbench/commit/62400daf314926a0cd7bfd916997e9203e91f8b5))
* patch absl help output when running via uvx/launcher ([85048e2](https://github.com/GoogleCloudPlatform/evalbench/commit/85048e2760d7951351423facbf0c6fa2106b439e))
* prevent silent errors on DB query timeouts and extend deadline ([#406](https://github.com/GoogleCloudPlatform/evalbench/issues/406)) ([fbbd31d](https://github.com/GoogleCloudPlatform/evalbench/commit/fbbd31d42a3af782411ae1e0c131f4ef2beef143))
* surface eval failures instead of silently terminating or crashing ([#398](https://github.com/GoogleCloudPlatform/evalbench/issues/398)) ([9c36108](https://github.com/GoogleCloudPlatform/evalbench/commit/9c361083f53ae3b8ae622aafedd7d483701ca413))

## [1.7.1](https://github.com/GoogleCloudPlatform/evalbench/compare/v1.7.0...v1.7.1) (2026-05-07)


### Bug Fixes

* trigger release-please for username/password issue ([#371](https://github.com/GoogleCloudPlatform/evalbench/issues/371)) ([506a717](https://github.com/GoogleCloudPlatform/evalbench/commit/506a71712062ded66108900460cbb73afc2a9a0c))

## [1.7.0](https://github.com/GoogleCloudPlatform/evalbench/compare/v1.6.0...v1.7.0) (2026-05-05)


### Features

* add Dataform scorers and plumb isolated fake_home workspace directory tracking ([#349](https://github.com/GoogleCloudPlatform/evalbench/issues/349)) ([b4ddfda](https://github.com/GoogleCloudPlatform/evalbench/commit/b4ddfda9241eae431ea143ea87c5cb8a99cea989))
* Add dbt Scorers for Agent Evaluations ([#367](https://github.com/GoogleCloudPlatform/evalbench/issues/367)) ([5496d59](https://github.com/GoogleCloudPlatform/evalbench/commit/5496d59948b6e6f86322c93e25aecc664ed5e73c))
* Add GCS Artifacts Reporter for Agent Evaluations ([#366](https://github.com/GoogleCloudPlatform/evalbench/issues/366)) ([11def06](https://github.com/GoogleCloudPlatform/evalbench/commit/11def06bc3f7a68acf17c890127dda13c0ebe50c))
* implement lifecycle execution for setup and teardown scripts ([#360](https://github.com/GoogleCloudPlatform/evalbench/issues/360)) ([9de38da](https://github.com/GoogleCloudPlatform/evalbench/commit/9de38da0fca549b8e160044efe6891e630607450))


### Bug Fixes

* correct indentation in eval_service.py to resolve SyntaxError ([8512441](https://github.com/GoogleCloudPlatform/evalbench/commit/851244137ddc01271216cfe44c5bc090e0ab5bac))
* correct return signature in base Orchestrator.process() ([ad8228e](https://github.com/GoogleCloudPlatform/evalbench/commit/ad8228e0db3bea785b030da354020ebc8e6b83df))
* correct return signature in remaining Orchestrators ([b78a9e9](https://github.com/GoogleCloudPlatform/evalbench/commit/b78a9e9759b364755b26898e459a1821cdae1b6f))
* pass None for missing metrics parameter in AgentOrchestrator results initialization ([c72c758](https://github.com/GoogleCloudPlatform/evalbench/commit/c72c7580dedc3fdfe82121d229c2582680d13a4e))

## [1.6.0](https://github.com/GoogleCloudPlatform/evalbench/compare/v1.5.0...v1.6.0) (2026-04-30)


### Features

* add exponential backoff for Gemini 429 resource exhausted errors ([#352](https://github.com/GoogleCloudPlatform/evalbench/issues/352)) ([11d4236](https://github.com/GoogleCloudPlatform/evalbench/commit/11d423658a0b79385e5e05644cb614b32674b0dd))
* allow execution of mixed DDL and DML statements in Spanner driver ([#351](https://github.com/GoogleCloudPlatform/evalbench/issues/351)) ([64c0b63](https://github.com/GoogleCloudPlatform/evalbench/commit/64c0b630ac95e9ad372afa516d6dc7b34be87ec9))
* chunk Spanner DDL statements into groups of 10 to avoid limits ([#353](https://github.com/GoogleCloudPlatform/evalbench/issues/353)) ([306caad](https://github.com/GoogleCloudPlatform/evalbench/commit/306caad98bb5ee6825d834441edbf3a95067b030))
* handle quoted fields in CSV setup data ([#350](https://github.com/GoogleCloudPlatform/evalbench/issues/350)) ([3ba2334](https://github.com/GoogleCloudPlatform/evalbench/commit/3ba2334d5a816fb4d4614a814e9c8a0a53ab1059))
* handle recursive dependency cleanup in Spanner table drop ([#356](https://github.com/GoogleCloudPlatform/evalbench/issues/356)) ([3eb4d45](https://github.com/GoogleCloudPlatform/evalbench/commit/3eb4d45c2ecbc8bda538f5df7748f32e77ca0b17))
* use parameterized queries for data insertion in MySQL, Postgres, and SQLite ([#358](https://github.com/GoogleCloudPlatform/evalbench/issues/358)) ([733724d](https://github.com/GoogleCloudPlatform/evalbench/commit/733724d9978b73c274dd0a489b1c35cd78c2cb75))


### Bug Fixes

* ensure setup and cleanup sql run for ddl and dml queries ([#354](https://github.com/GoogleCloudPlatform/evalbench/issues/354)) ([89b7c4d](https://github.com/GoogleCloudPlatform/evalbench/commit/89b7c4d438680cf3c96d6399d72fc46ff1ad6bdd))

## [1.5.0](https://github.com/GoogleCloudPlatform/evalbench/compare/v1.4.0...v1.5.0) (2026-04-26)


### Features

* add support for custom host configuration and insecure gRPC channels via environment variables ([#336](https://github.com/GoogleCloudPlatform/evalbench/issues/336)) ([05efee0](https://github.com/GoogleCloudPlatform/evalbench/commit/05efee0c3d4b9d81120fadccd5261be89ae8fd19))


### Bug Fixes

* **geminicli:** resolve extension names from local manifests to apply settings ([#338](https://github.com/GoogleCloudPlatform/evalbench/issues/338)) ([4d82afe](https://github.com/GoogleCloudPlatform/evalbench/commit/4d82afeb814c0221b75de94e208c15041f3d2b75))

## [1.4.0](https://github.com/GoogleCloudPlatform/evalbench/compare/v1.3.1...v1.4.0) (2026-04-15)


### Features

* **scorer/llmrater:** add fallback to SQL logic comparison for empty results ([#326](https://github.com/GoogleCloudPlatform/evalbench/issues/326)) ([d168ac0](https://github.com/GoogleCloudPlatform/evalbench/commit/d168ac0233eb2fad3fb26d01086ac262a916d9cd))

## [1.3.1](https://github.com/GoogleCloudPlatform/evalbench/compare/v1.3.0...v1.3.1) (2026-04-10)


### Bug Fixes

* **databases/alloydb:** restore correct use_adc flag behavior ([#315](https://github.com/GoogleCloudPlatform/evalbench/issues/315)) ([909e11d](https://github.com/GoogleCloudPlatform/evalbench/commit/909e11d29a095425b9f8247b4abcc9bc2fcb24d3))
* **generators/query_data_api:** add retry support for transient API errors ([#317](https://github.com/GoogleCloudPlatform/evalbench/issues/317)) ([e5fdead](https://github.com/GoogleCloudPlatform/evalbench/commit/e5fdeadcbab141b0e3cbb69bff72c874cb289085))

## [1.3.0](https://github.com/GoogleCloudPlatform/evalbench/compare/v1.2.0...v1.3.0) (2026-04-09)


### Features

* Add summary_in_response and improve LLM rater resilience ([#311](https://github.com/GoogleCloudPlatform/evalbench/issues/311)) ([68b72ee](https://github.com/GoogleCloudPlatform/evalbench/commit/68b72ee375ac949e8601256125728b6dafc96622))

## [1.2.0](https://github.com/GoogleCloudPlatform/evalbench/compare/v1.1.0...v1.2.0) (2026-04-07)


### Features

* **adc:** support ADC for database authentication ([#306](https://github.com/GoogleCloudPlatform/evalbench/issues/306)) ([6cb05e6](https://github.com/GoogleCloudPlatform/evalbench/commit/6cb05e64e7993876971b465f7a8859ea5788e3ef))
* add Cloud Run support with entrypoint script, custom CSS, and environment-based XSRF configuration ([82fdeca](https://github.com/GoogleCloudPlatform/evalbench/commit/82fdeca112220560e83c4f7ccde16b4598ef0e5c))
* add UV_NO_SYNC support to run script and update Dockerfile and cloudbuild configuration accordingly ([43731f9](https://github.com/GoogleCloudPlatform/evalbench/commit/43731f90d138d920edf1e4ef6bf1000c0644ef3d))
* allow database name mapping via config ([#303](https://github.com/GoogleCloudPlatform/evalbench/issues/303)) ([3e8d25a](https://github.com/GoogleCloudPlatform/evalbench/commit/3e8d25aced3403611e26465533faccfb2449ad4d))
* **geminicli:** populate adc in fake home ([01c9c5b](https://github.com/GoogleCloudPlatform/evalbench/commit/01c9c5b7f1cc14861415f5aee8c3bb99da6ab2a0))
* **geminicli:** populate adc in fake home ([ce06c9b](https://github.com/GoogleCloudPlatform/evalbench/commit/ce06c9b934ace4c3d7a45bb502a26961c36583df))
* implement on_load logic to auto-select job directory from query parameters ([4691de4](https://github.com/GoogleCloudPlatform/evalbench/commit/4691de485c139c5a770e61161d3db7efa0b0e738))


### Bug Fixes

* consolidate experiment_config flag into util/flags.py ([#304](https://github.com/GoogleCloudPlatform/evalbench/issues/304)) ([432d11e](https://github.com/GoogleCloudPlatform/evalbench/commit/432d11e4813087f66a1b098bc4dbe8a57c4fb299))
* handle empty queries safely, ensure golden execution, and parse config robustly ([#265](https://github.com/GoogleCloudPlatform/evalbench/issues/265)) ([9ba022b](https://github.com/GoogleCloudPlatform/evalbench/commit/9ba022be63d43fb66ff04771efa82fa8feb0c04d))
* remove backticks from sanitized SQL strings ([#297](https://github.com/GoogleCloudPlatform/evalbench/issues/297)) ([4e4e201](https://github.com/GoogleCloudPlatform/evalbench/commit/4e4e2011fda461ef626648f4c0d67183064e1e9d))

## [1.1.0](https://github.com/GoogleCloudPlatform/evalbench/compare/v1.0.0...v1.1.0) (2026-03-20)


### Features

* Add a Gemini-powered dataset translation tool. ([#257](https://github.com/GoogleCloudPlatform/evalbench/issues/257)) ([a5c0359](https://github.com/GoogleCloudPlatform/evalbench/commit/a5c03596d851becbd82bb89b65399580bdd738d9))
* Add Cloud Run support and make the server port configurable via… ([#234](https://github.com/GoogleCloudPlatform/evalbench/issues/234)) ([34110b1](https://github.com/GoogleCloudPlatform/evalbench/commit/34110b1266709a667bb3aca3be5a514b51262cfe))
* add evalbench release pipeline and bundling ([#276](https://github.com/GoogleCloudPlatform/evalbench/issues/276)) ([a68b348](https://github.com/GoogleCloudPlatform/evalbench/commit/a68b348a6d548854dc693ad596f276c8fa24091a))
* Add Gemini 3.0 Pro and 3.1 Pro preview model configurations ([f8f036c](https://github.com/GoogleCloudPlatform/evalbench/commit/f8f036cb441ebf5cc3562c2484243dfbb0b347e8))
* add QueryData API generator and refactor SQLGenWork ([#281](https://github.com/GoogleCloudPlatform/evalbench/issues/281)) ([44d07dc](https://github.com/GoogleCloudPlatform/evalbench/commit/44d07dc245307b67f83912737accda47024c826a))
* Add remote MCP server connectivity verification ([7bf5716](https://github.com/GoogleCloudPlatform/evalbench/commit/7bf57162671bd1c1dec1ade4a6ceb1aea4ef95fc))
* Add remote MCP server connectivity verification ([a64aa37](https://github.com/GoogleCloudPlatform/evalbench/commit/a64aa37ec1bc3facea65a3880333aeb75625135b))
* Add support for syncing Gemini CLI skills to fake home ([7e2265b](https://github.com/GoogleCloudPlatform/evalbench/commit/7e2265b51d3e51411b6812c24b5f89975b4a7fbe))
* Configure a dedicated home directory and user for evalbench within the Docker container. ([89238f5](https://github.com/GoogleCloudPlatform/evalbench/commit/89238f5cc6a1db6cdd55c519d83b714efd0bbd7f))
* Configure GCS FUSE for session management and expose new ports for UI and metrics. ([b02489e](https://github.com/GoogleCloudPlatform/evalbench/commit/b02489ec731a618e7d74a0fffce4d4f55d624c13))
* Enable session-specific fake home directories for Gemini CLI and improve JSON parsing, while passing the session ID to the generator configuration. ([0e0c06b](https://github.com/GoogleCloudPlatform/evalbench/commit/0e0c06be8c53ad9496742d0ec28a85a6d4829506))
* Enhance Evalbench Viewer UI ([#252](https://github.com/GoogleCloudPlatform/evalbench/issues/252)) ([e3a2f95](https://github.com/GoogleCloudPlatform/evalbench/commit/e3a2f95d5ea0e8656a3291dc5333865a058f0999))
* Enhance results directory discovery in the viewer and ensure the CSV reporter outputs to a shared volume when running in server mode. ([a4761e1](https://github.com/GoogleCloudPlatform/evalbench/commit/a4761e1b0f71dc3277b9fad18751f828fa7087a6))
* Install Node.js via NodeSource PPA, consolidating package installations and removing NVM. ([a9f2741](https://github.com/GoogleCloudPlatform/evalbench/commit/a9f2741edeacde54ef7fc5c45befdaef2a406edd))
* Introduce Horizontal Pod Autoscaler, offload blocking evaluatio… ([#269](https://github.com/GoogleCloudPlatform/evalbench/issues/269)) ([a639282](https://github.com/GoogleCloudPlatform/evalbench/commit/a6392823a8be9d8e0b3be02b41a5f641b65c7a5a))
* Introduce Horizontal Pod Autoscaler, offload blocking evaluation tasks to a thread pool, and enhance session manager robustness. ([6024fb3](https://github.com/GoogleCloudPlatform/evalbench/commit/6024fb327b5f92e20991aa2236e2d39c75414c27))
* Multi run orchestrator ([#258](https://github.com/GoogleCloudPlatform/evalbench/issues/258)) ([aec92c9](https://github.com/GoogleCloudPlatform/evalbench/commit/aec92c9f3a185aaeffb883c7836c109d833be9c5))
* Schema, Database Instantiation ([#259](https://github.com/GoogleCloudPlatform/evalbench/issues/259)) ([dcb8bf6](https://github.com/GoogleCloudPlatform/evalbench/commit/dcb8bf64e1f823b5701d99205bc7a92aadd467c8))
* **spanner:** Improve and extend support for Spanner Client ([#247](https://github.com/GoogleCloudPlatform/evalbench/issues/247)) ([ac6625a](https://github.com/GoogleCloudPlatform/evalbench/commit/ac6625af550d2b9475f3a53fc5c36a6bfc97b3e1))
* Sync Gemini CLI skills into fake_home ([93e6265](https://github.com/GoogleCloudPlatform/evalbench/commit/93e6265f65c9b4e7d26242e2f257e1d4b0fdb7e8))


### Bug Fixes

* Configure absl.logging to output to stdout and initialize its handler. ([560d0ee](https://github.com/GoogleCloudPlatform/evalbench/commit/560d0ee79a3f6a22702295aa27be7312d40fca24))
* Correct Gemini CLI response parsing to strip markdown code blocks and remove a redundant prompt argument, and update Makefile container names, pre-run cleanup, and volume mount paths. ([#275](https://github.com/GoogleCloudPlatform/evalbench/issues/275)) ([daa0821](https://github.com/GoogleCloudPlatform/evalbench/commit/daa08214a2cfcabf2d4a074c5329e860b2063377))
* **dataset:** preserve multi-dialect golden_sql for BIRD ([#262](https://github.com/GoogleCloudPlatform/evalbench/issues/262)) ([12ccf98](https://github.com/GoogleCloudPlatform/evalbench/commit/12ccf98e95f046c811dbf3fd96d6d50ba25594f4))
* handle empty MySQL passwords and add Cloud SQL support to ensure_database_exists ([#268](https://github.com/GoogleCloudPlatform/evalbench/issues/268)) ([beef7ec](https://github.com/GoogleCloudPlatform/evalbench/commit/beef7ec3094fa5e89eb79c3851e5bd3c0d7f9e0e))
* implement timeouts to prevent thread hanging in evaluator ([#266](https://github.com/GoogleCloudPlatform/evalbench/issues/266)) ([bb77c2f](https://github.com/GoogleCloudPlatform/evalbench/commit/bb77c2fb30e6164fbd1e577cfbfad4fc8f3d2fa1))
* prevent execution thread deadlocks and db connection leaks ([#267](https://github.com/GoogleCloudPlatform/evalbench/issues/267)) ([265fee8](https://github.com/GoogleCloudPlatform/evalbench/commit/265fee875710c474982eda130b40c894c55cbf75))
* Prevent logging handler from closing sys.stdout by wrapping it in an `UncloseableStream`. ([d7c453e](https://github.com/GoogleCloudPlatform/evalbench/commit/d7c453ed40b864f395f13cc49899c3f6bffee4c2))
* various improvements, fixes to the SpannerDB driver ([#264](https://github.com/GoogleCloudPlatform/evalbench/issues/264)) ([5c6f425](https://github.com/GoogleCloudPlatform/evalbench/commit/5c6f425cdb407f8f792426c7d2f222ffb525452f))
