from __future__ import annotations

import sys

import benchmark_template_queries as btq


if __name__ == "__main__":
    # Keep Graphlite as a separate entrypoint while reusing shared orchestration.
    if "--engine" not in sys.argv:
        sys.argv.extend(["--engine", "graphlite"])
    btq.main()
