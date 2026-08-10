#!/usr/bin/env bash
# 下载 epubcheck 5.3.0 到本目录（EPUB 硬验收依赖）。
# 用法：bash tools/epubcheck/下载.sh
# 依赖：本机 Java 11+
set -e
cd "$(dirname "$0")"
URL="https://github.com/w3c/epubcheck/releases/download/v5.3.0/epubcheck-5.3.0.zip"
echo "下载 epubcheck 5.3.0 ..."
curl -sL -o epubcheck.zip "$URL"
unzip -q -o epubcheck.zip
rm epubcheck.zip
echo "完成: $(ls epubcheck-5.3.0/epubcheck.jar)"
echo "校验: java -jar epubcheck-5.3.0/epubcheck.jar --version"
