#!/usr/bin/env bash
# 并发测试工具 - Linux 启动器
# 只做环境检测、依赖安装和交互命令行，不修改任何 Python 文件
set -u
export PYTHONUTF8=1
export PYTHONIOENCODING=UTF-8

cd "$(dirname "$0")" || exit 1

echo "=============================================="
echo "  并发测试工具   Linux 启动器"
echo "=============================================="
echo

fail() {
  echo "[失败] $*" >&2
  echo "请按提示处理后重新运行本脚本。" >&2
  exit 1
}

echo "[1/4] 检查项目文件 ..."
[ -f main.py ] || fail "缺少 main.py，请把整个项目文件夹拷贝过来。"
[ -f engine.py ] || fail "缺少 engine.py，请把整个项目文件夹拷贝过来。"
echo "      项目文件齐全"

echo "[2/4] 检测 Python 3.11 及以上环境 ..."
find_python() {
  local cand ver major minor
  if [ -n "${VIRTUAL_ENV:-}" ] && [ -x "$VIRTUAL_ENV/bin/python" ]; then
    echo "$VIRTUAL_ENV/bin/python"
    return 0
  fi
  for cand in "${PYBIN:-}" python3 python python3.14 python3.13 python3.12 python3.11 python3.10; do
    [ -n "$cand" ] || continue
    command -v "$cand" >/dev/null 2>&1 || continue
    ver=$("$cand" -c 'import sys;print("%d %d"%sys.version_info[:2])' 2>/dev/null) || continue
    major=${ver%% *}
    minor=${ver##* }
    if [ "$major" -ge 3 ] && [ "$minor" -ge 11 ] 2>/dev/null; then
      command -v "$cand"
      return 0
    fi
  done
  return 1
}

PYBIN=$(find_python) || fail "未找到 Python 3.11+，请先安装：
  Ubuntu / Debian : sudo apt update && sudo apt install -y python3 python3-pip
  CentOS / RHEL   : sudo dnf install -y python3.11 python3-pip
  macOS           : brew install python@3.11
也可以用 pyenv / conda 创建 3.11 以上环境后重试。"
echo "      可用 Python: $PYBIN"

echo "[3/4] 检测依赖包 aiohttp / rich ..."
if ! "$PYBIN" -m pip --version >/dev/null 2>&1; then
  echo "      缺少 pip，尝试 ensurepip ..."
  "$PYBIN" -m ensurepip --upgrade >/dev/null 2>&1 || fail "pip 不可用，请先修复 python3 -m ensurepip --upgrade"
fi

install_pkgs() {
  "$PYBIN" -m pip install --disable-pip-version-check -i https://pypi.tuna.tsinghua.edu.cn/simple "$@" >/dev/null 2>&1 \
    || "$PYBIN" -m pip install --disable-pip-version-check "$@" >/dev/null 2>&1
}

if "$PYBIN" -c "import aiohttp,rich" >/dev/null 2>&1; then
  echo "      依赖已存在，跳过安装"
else
  echo "      正在安装 aiohttp 与 rich ..."
  if ! install_pkgs aiohttp rich; then
    if [ -z "${VIRTUAL_ENV:-}" ]; then
      echo "      系统 pip 安装失败，尝试在项目目录创建 .venv ..."
      if [ ! -x .venv/bin/python ]; then
        "$PYBIN" -m venv .venv >/dev/null 2>&1 || fail "创建虚拟环境失败，Debian/Ubuntu 可能需要: sudo apt install python3-venv"
      fi
      PYBIN="$PWD/.venv/bin/python"
      install_pkgs aiohttp rich || fail "依赖安装失败，请检查网络或手动执行: $PYBIN -m pip install aiohttp rich"
    else
      fail "依赖安装失败，请检查网络或手动执行: $PYBIN -m pip install aiohttp rich"
    fi
  fi
fi

"$PYBIN" -c "import aiohttp,rich,engine,sys;print('      import ok: '+sys.version.split()[0])" >/dev/null 2>&1 \
  || fail "依赖校验失败，请手动执行: $PYBIN -c 'import aiohttp,rich,engine'"

echo "[4/4] 环境检查通过"
echo "----------------------------------------------"
"$PYBIN" -c "import sys,aiohttp,rich,os;print('   Python : '+sys.version.split()[0]);print('   位置   : '+sys.executable);print('   aiohttp: '+aiohttp.__version__);print('   rich   : '+__import__('importlib.metadata',fromlist=['version']).version('rich'));print('   CPU核  : '+str(os.cpu_count()))"
echo "----------------------------------------------"

if [ "$#" -gt 0 ]; then
  echo "[启动] main.py $*"
  echo
  "$PYBIN" main.py "$@"
  echo
fi

echo "=============================================="
echo "环境检查完毕，解释器: $PYBIN"
echo "直接在这里输入命令回车执行，输入 exit 退出。"
echo "示例: python3 main.py --help"
echo "      python3 main.py -u https://example.com -c 500 -d 30"
echo "      python3 main.py -u https://example.com --mode step --step-max 3000"
echo "=============================================="
echo

empty_cnt=0
while true; do
  cmd=""
  read -r -p "命令> " cmd || { echo; break; }
  if [ -z "$cmd" ]; then
    empty_cnt=$((empty_cnt + 1))
    if [ "$empty_cnt" -ge 2 ]; then
      echo "未读取到命令，退出。"
      break
    fi
    continue
  fi
  empty_cnt=0

  case "$cmd" in
    exit|quit)
      break
      ;;
    py|python|python3)
      "$PYBIN"
      ;;
    py\ *|python\ *|python3\ *)
      rest=${cmd#* }
      PYBIN="$PYBIN" bash -c '"$PYBIN" '"$rest"
      ;;
    main.py*)
      PYBIN="$PYBIN" bash -c '"$PYBIN" '"$cmd"
      ;;
    *)
      bash -c "$cmd"
      ;;
  esac
done

echo "已退出。"
