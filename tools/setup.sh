#!/usr/bin/env bash
# Build a pinned, patched KLEE into a user-owned prefix. Run with bash.
set -euo pipefail
repo_root=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)
prefix="${ODA_INSTALL_ROOT:-$HOME/.local/share/klee-odallm}"
jobs=2
system_deps=0
while (($#)); do
  case "$1" in
    --prefix) prefix=$2; shift 2 ;;
    --jobs) jobs=$2; shift 2 ;;
    --system-deps) system_deps=1; shift ;;
    --help) echo 'bash tools/setup.sh [--system-deps] [--prefix DIR] [--jobs N]'; exit 0 ;;
    *) echo "Unknown argument: $1" >&2; exit 2 ;;
  esac
done
[[ $(uname -s) == Linux && $(uname -m) == x86_64 ]] || {
  echo 'Use x86_64 Ubuntu 22.04, WSL2 or a Linux VM.' >&2; exit 1;
}
[[ $jobs =~ ^[1-9][0-9]*$ ]] || { echo '--jobs must be positive' >&2; exit 2; }
if ((system_deps)); then
  elevate=()
  if ((EUID != 0)); then elevate=(sudo); fi
  "${elevate[@]}" apt-get update
  "${elevate[@]}" apt-get install -y git build-essential cmake clang-13 llvm-13 llvm-13-dev \
    libclang-rt-13-dev libz3-dev libsqlite3-dev zlib1g-dev libssl-dev pkg-config \
    python3 python3-venv python3-pip
fi
for tool in git cmake clang-13 llvm-config-13 python3; do
  command -v "$tool" >/dev/null || { echo "Missing $tool; use --system-deps on Ubuntu 22.04" >&2; exit 1; }
done
mkdir -p -- "$prefix"
prefix=$(cd -- "$prefix" && pwd)
revision=92ee8201a050184aacaaeef645ade491f5c93c41
patches=("$repo_root/examples/online_summary/klee-v3.2-online-c-complete.patch"
         "$repo_root/examples/online_summary/klee-v3.2-entry-checkpoint.patch"
         "$repo_root/examples/online_summary/klee-v3.2-entry-contract.patch"
         "$repo_root/examples/online_summary/klee-v3.2-live-entry.patch"
         "$repo_root/examples/online_summary/klee-v3.2-relational-summary.patch")
memory_patch="$repo_root/tools/patch_klee_memory_domain.py"
patch_digest=$(cat -- "${patches[@]}" "$memory_patch" | sha256sum | cut -d' ' -f1)
# A new patch set gets a separate source/build tree; never reset a user's checkout.
source_dir="$prefix/src/klee-$revision-${patch_digest:0:12}"
build_dir="$prefix/build/klee-${patch_digest:0:12}"
if [[ ! -d $source_dir ]]; then
  mkdir -p -- "$(dirname -- "$source_dir")"
  git init -q "$source_dir"
  git -C "$source_dir" remote add origin https://github.com/klee/klee.git
  git -C "$source_dir" fetch --depth 1 origin "$revision"
  git -C "$source_dir" checkout -q --detach FETCH_HEAD
fi
[[ $(git -C "$source_dir" rev-parse HEAD) == "$revision" ]] || {
  echo "Unexpected KLEE revision at $source_dir" >&2; exit 1;
}
marker="$source_dir/.git/oda-patched-diff.sha256"
if [[ -f $marker ]]; then
  [[ $(git -C "$source_dir" diff --binary | sha256sum | cut -d' ' -f1) == $(cat "$marker") ]] || {
    echo "KLEE source was edited after setup: $source_dir; preserve it and choose a new prefix." >&2; exit 1;
  }
else
  git -C "$source_dir" diff --quiet || {
    echo "Incomplete or modified KLEE patch tree: $source_dir; use a new prefix." >&2; exit 1;
  }
  for patch_file in "${patches[@]}"; do
    git -C "$source_dir" apply --check "$patch_file"
    git -C "$source_dir" apply "$patch_file"
  done
  python3 "$memory_patch" "$source_dir" "$source_dir/.git/oda-memory-domain-evidence"
  git -C "$source_dir" diff --binary | sha256sum | cut -d' ' -f1 > "$marker"
fi
python3 -m venv "$prefix/venv"
"$prefix/venv/bin/python" -m pip install -r "$repo_root/requirements.txt"
cmake -S "$source_dir" -B "$build_dir" \
  -DCMAKE_BUILD_TYPE=Release -DCMAKE_INSTALL_PREFIX="$prefix/runtime" \
  -DCMAKE_INSTALL_LIBDIR=lib -DLLVM_DIR="$(llvm-config-13 --cmakedir)" \
  -DLLVMCC="$(command -v clang-13)" -DLLVMCXX="$(command -v clang++-13)" \
  -DENABLE_SOLVER_Z3=ON -DENABLE_SOLVER_STP=OFF -DENABLE_SOLVER_METASMT=OFF \
  -DENABLE_TCMALLOC=OFF -DENABLE_POSIX_RUNTIME=OFF \
  -DENABLE_UNIT_TESTS=OFF -DENABLE_SYSTEM_TESTS=OFF -DENABLE_DOCS=OFF
cmake --build "$build_dir" --parallel "$jobs"
cmake --install "$build_dir"
{
  printf 'source %q\n' "$prefix/venv/bin/activate"
  printf 'export ODA_KLEE_BIN=%q\n' "$prefix/runtime/bin/klee"
  printf 'export ODA_KLEE_ROOT=%q\n' "$prefix/runtime"
  printf 'export ODA_CHECKPOINT_KLEE_BIN=%q\n' "$prefix/runtime/bin/klee"
  printf 'export ODA_CHECKPOINT_KLEE_SRC=%q\n' "$source_dir"
  printf 'export ODA_CLANG=clang-13\n'
} > "$prefix/env.sh"
source "$prefix/env.sh"
python "$repo_root/tools/doctor.py"
printf '\nReady. In each shell: source %q\n' "$prefix/env.sh"
