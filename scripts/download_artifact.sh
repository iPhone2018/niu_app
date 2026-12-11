#!/bin/bash
# 分块并发下载 GitHub Actions 产物并合并（12 份并发）
set -e
cd "$(dirname "$0")/.."   # 回到仓库根目录

ARTIFACT_ID="${ARTIFACT_ID:-16489126979}"
SIZE="${SIZE:-54924144}"
N="${N:-12}"
CH=$(( (SIZE + N - 1) / N ))
EXPECT_SHA256="${EXPECT_SHA256:-d4b24b309ede26446edf34103a198815339ce28b7f84dd9f574f963f19195cb9}"
PROXY="${PROXY:-http://127.0.0.1:7897}"

rm -rf dist/chunks dist/niu_app-windows-exe.zip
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
> dist/niu_app-windows-exe.zip
for i in $(seq 0 $((N-1))); do cat "dist/chunks/part_${i}" >> dist/niu_app-windows-exe.zip; done

got_size=$(stat -f%z dist/niu_app-windows-exe.zip)
got_sha=$(shasum -a 256 dist/niu_app-windows-exe.zip | awk '{print $1}')
echo "[*] 合并完成：大小 $got_size / $SIZE，sha256=$got_sha"
if [ "$got_size" -ne "$SIZE" ]; then echo "[!] 大小不符"; exit 1; fi
if [ "$got_sha" != "$EXPECT_SHA256" ]; then echo "[!] sha256 校验失败"; exit 1; fi
echo "[+] ✅ 大小与 sha256 校验全部通过"

# 解压
rm -rf dist/niu_app-windows-exe
unzip -q -o dist/niu_app-windows-exe.zip -d dist/niu_app-windows-exe
rm -rf dist/chunks
ls -l dist/niu_app-windows-exe
echo "[+] ✅ 已解压到 dist/niu_app-windows-exe/"
