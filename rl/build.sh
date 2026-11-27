#!/usr/bin/env bash
# Builds the Python extension (rl/py) in release and copies it to
# rl/python/buckshot_rl/_native.so, so `PYTHONPATH=rl/python` imports
# `buckshot_rl`. Runs in the dev shell where Nix is installed.
set -euo pipefail

here=$(cd "$(dirname "$0")" && pwd)
if [ -z "${IN_NIX_SHELL:-}" ] && command -v nix >/dev/null; then
  exec nix develop "$here/.." -c bash "$0" "$@"
fi

cd "$here"
# PyO3 builds against this interpreter, the one the tests run.
export PYO3_PYTHON="${PYO3_PYTHON:-$(command -v python3)}"
cargo build --release -p buckshot-env-py
# The cdylib is named for the crate's lib name: .so on Linux, .dylib on macOS.
for built in target/release/libbuckshot_env.so target/release/libbuckshot_env.dylib; do
  if [ -f "$built" ]; then
    cp "$built" python/buckshot_rl/_native.so
    echo "built $here/python/buckshot_rl/_native.so"
    exit 0
  fi
done
echo "no libbuckshot_env library in target/release" >&2
exit 1
