#!/bin/bash
# 分块并发下载 GitHub Actions 产物并合并（默认 12 份并发）
#
# 用法：
#   bash scripts/download_artifact.sh            # 自动取最新一次构建的产物
#   ARTIFACT_ID=16859325414 bash scripts/...     # 指定产物 ID（大小/校验值仍自动补全）
#   DRY_RUN=1 bash scripts/...                   # 仅解析并打印产物信息，不下载
#
# 可选环境变量：
#   REPO           仓库全名，默认 iPhone2018/niu_app
#   ARTIFACT_NAME  产物名，默认 niu_app-windows-exe
#   ARTIFACT_ID    指定产物 ID；不传则自动取最新未过期产物
#   SIZE           覆盖产物字节数
#   EXPECT_SHA256  覆盖期望 sha256；API 提供 digest 时自动获取
#   N              分块数，默认 12
#   PROXY          代理地址，默认 http://127.0.0.1:7897
set -euo pipefail
cd "$(dirname "$0")/.."   # 回到仓库根目录

REPO="${REPO:-iPhone2018/niu_app}"
ARTIFACT_NAME="${ARTIFACT_NAME:-niu_app-windows-exe}"
N="${N:-12}"
PROXY="${PROXY:-http://127.0.0.1:7897}"

command -v gh >/dev/null 2>&1 || { echo "[!] 未找到 gh，请先安装 GitHub CLI 并执行 gh auth login"; exit 1; }
command -v unzip >/dev/null 2>&1 || { echo "[!] 未找到 unzip"; exit 1; }

file_size() { stat -f%z "$1" 2>/dev/null || stat -c%s "$1"; }
sha256_of() {
  if command -v shasum >/dev/null 2>&1; then shasum -a 256 "$1" | awk '{print $1}'
  else sha256sum "$1" | awk '{print $1}'; fi
}

GH_ENV=(env HTTPS_PROXY="$PROXY" HTTP_PROXY="$PROXY" https_proxy="$PROXY" http_proxy="$PROXY")
JQ_FIELDS='[.id, .size_in_bytes, (.digest // ""), .created_at, (.workflow_run.head_sha // "")] | @tsv'

# ---------- 解析目标产物（ID / 大小 / sha256） ----------
if [ -n "${ARTIFACT_ID:-}" ]; then
  echo "[*] 使用指定产物 ID：$ARTIFACT_ID"
  META=$("${GH_ENV[@]}" gh api "repos/${REPO}/actions/artifacts/${ARTIFACT_ID}" --jq "$JQ_FIELDS") \
    || { echo "[!] 查询产物 $ARTIFACT_ID 失败（检查网络/代理/权限）"; exit 1; }
else
  echo "[*] 查询最新产物：${REPO} / ${ARTIFACT_NAME}"
  META=$("${GH_ENV[@]}" gh api "repos/${REPO}/actions/artifacts?per_page=100" --jq \
    "[.artifacts[] | select(.name==\"${ARTIFACT_NAME}\" and (.expired|not))] as \$a
     | if (\$a|length)==0 then \"\" else (\$a | sort_by(.created_at) | last | ${JQ_FIELDS}) end") \
    || { echo "[!] 查询产物列表失败（检查网络/代理/权限）"; exit 1; }
fi

if [ -z "${META:-}" ]; then echo "[!] 未找到可用产物：${ARTIFACT_NAME}"; exit 1; fi

IFS=$'\t' read -r FOUND_ID FOUND_SIZE FOUND_DIGEST FOUND_CREATED FOUND_SHA <<< "$META"
ARTIFACT_ID="${ARTIFACT_ID:-$FOUND_ID}"
SIZE="${SIZE:-$FOUND_SIZE}"
EXPECT_SHA256="${EXPECT_SHA256:-${FOUND_DIGEST#sha256:}}"
CH=$(( (SIZE + N - 1) / N ))

echo "[*] 产物名称    ：${ARTIFACT_NAME}"
echo "[*] 产物 ID     ：${ARTIFACT_ID}"
echo "[*] 大小        ：${SIZE} 字节"
echo "[*] 构建时间    ：${FOUND_CREATED}"
if [ -n "$FOUND_SHA" ]; then echo "[*] 对应提交    ：${FOUND_SHA:0:7}"; fi
if [ -n "$EXPECT_SHA256" ]; then
  echo "[*] 期望 SHA256 ：${EXPECT_SHA256}"
else
  echo "[*] 期望 SHA256 ：（API 未提供，仅校验大小）"
fi

if [ "${DRY_RUN:-0}" = "1" ]; then echo "[+] DRY_RUN：仅解析产物信息，未执行下载"; exit 0; fi

rm -rf dist/chunks "dist/${ARTIFACT_NAME}.zip"
mkdir -p dist/chunks

# 每次都重新换取签名地址（签名有时效）
TOKEN=$(gh auth token)
URL=$(curl -sI -x "$PROXY" -H "Authorization: Bearer $TOKEN" \
  "https://api.github.com/repos/iPhone2018/niu_app/actions/artifacts/${ARTIFACT_ID}/zip" \
  | tr -d '\r' | awk 'tolower($1)=="location:"{print $2}')
if [ -z "$URL" ]; then echo "[!] 未获取到下载地址"; exit 1; fi
echo "[*] 签名地址已获取"

export URL PROXY
pids=()
for i in $(seq 0 $((N-1))); do
  s=$((i*CH)); e=$((s+CH-1))
  [ $e -ge $SIZE ] && e=$((SIZE-1))
  (
    ok=0
    for try in 1 2 3; do
      if curl -s -x "$PROXY" -r "${s}-${e}" -o "dist/chunks/part_${i}" "$URL"; then
        got=$(stat -f%z "dist/chunks/part_${i}")
        want=$((e - s + 1))
        if [ "$got" -eq "$want" ]; then ok=1; break; fi
      fi
      sleep 1
    done
    if [ $ok -eq 1 ]; then echo "[+] 块 $i ($s-$e) 完成"; else echo "[!] 块 $i 失败"; exit 1; fi
  ) &
  pids+=($!)
done

fail=0
for p in "${pids[@]}"; do wait "$p" || fail=1; done
if [ $fail -ne 0 ]; then echo "[!] 有分块下载失败"; exit 1; fi

# 按顺序合并
> "dist/${ARTIFACT_NAME}.zip"
for i in $(seq 0 $((N-1))); do cat "dist/chunks/part_${i}" >> "dist/${ARTIFACT_NAME}.zip"; done

got_size=$(file_size "dist/${ARTIFACT_NAME}.zip")
got_sha=$(sha256_of "dist/${ARTIFACT_NAME}.zip")
echo "[*] 合并完成：大小 ${got_size} / ${SIZE}，sha256=${got_sha}"
if [ "$got_size" -ne "$SIZE" ]; then echo "[!] 大小不符（期望 ${SIZE}）"; exit 1; fi
if [ -n "$EXPECT_SHA256" ] && [ "$got_sha" != "$EXPECT_SHA256" ]; then
  echo "[!] sha256 校验失败（期望 ${EXPECT_SHA256}）"; exit 1
fi
if [ -n "$EXPECT_SHA256" ]; then
  echo "[+] ✅ 大小与 sha256 校验全部通过"
else
  echo "[+] ✅ 大小校验通过（API 未提供 sha256）"
fi

# 解压
rm -rf "dist/${ARTIFACT_NAME}"
unzip -q -o "dist/${ARTIFACT_NAME}.zip" -d "dist/${ARTIFACT_NAME}"
rm -rf dist/chunks
ls -l "dist/${ARTIFACT_NAME}"
echo "[+] ✅ 已解压到 dist/${ARTIFACT_NAME}/"
