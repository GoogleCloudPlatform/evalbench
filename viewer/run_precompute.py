import time
import sys
import os

# Add the directory containing precompute_trends to the path
sys.path.append(os.path.dirname(os.path.abspath(__file__)))

import precompute_trends
import precompute_dataset_quality
from precompute_lease import PrecomputeLease


def main():
    interval = int(os.environ.get("PRECOMPUTE_INTERVAL", 300))
    results_dir = precompute_trends.get_results_dir()
    while True:
        # Every instance runs this loop, but only the lease holder may write.
        with PrecomputeLease(results_dir) as lease:
            if lease:
                # Keep dataset quality independent of the slower trends pass.
                try:
                    precompute_dataset_quality.precompute()
                except Exception as e:
                    print(f"Error in precompute_dataset_quality: {e}")
                try:
                    precompute_trends.precompute(lease=lease)
                except Exception as e:
                    print(f"Error in precompute_trends: {e}")
        time.sleep(interval)


if __name__ == "__main__":
    main()
