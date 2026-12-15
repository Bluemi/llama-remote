#!/bin/bash

SCRIPT_NAME="llama-remote"

RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
CYAN='\033[0;36m'
NC='\033[0m'


echo -e "installing ${GREEN}$SCRIPT_NAME${NC}"

if ! command -v uv > /dev/null; then
	echo -e "  ${RED}ERROR:${NC} ${GREEN}uv${NC} is required (https://docs.astral.sh/uv/)"
	exit 1
fi

mkdir -p $HOME/.local/bin

SOURCE_PATH="$PWD/.venv/bin/$SCRIPT_NAME"
TARGET_PATH="$HOME/.local/bin/$SCRIPT_NAME"

if [ ! -d "$PWD/.venv" ]; then
	echo -e "  creating venv with ${CYAN}uv sync${NC} …"
	(cd "$PWD" && uv sync) || exit 1
fi

if [ ! -x "$SOURCE_PATH" ]; then
	echo -e "  ${RED}ERROR:${NC} $SOURCE_PATH not found - run ${CYAN}uv sync${NC} first"
	exit 1
fi

if [ -e "$TARGET_PATH" ]; then
	echo -e "  ${YELLOW}SKIP:${NC} $SCRIPT_NAME already exists at ${CYAN}$TARGET_PATH${NC}"
	exit 1
fi

echo -e "  creating symbolic link ${CYAN}$SOURCE_PATH${NC} -> ${CYAN}$TARGET_PATH${NC}"

ln -s "$SOURCE_PATH" "$TARGET_PATH"

if ! echo $PATH | grep "$HOME/\.local/bin" > /dev/null; then
	echo -e "  ${YELLOW}HINT:${NC} to make ${GREEN}$SCRIPT_NAME${NC} work you should add ${CYAN}$HOME/.local/bin${NC} to ${CYAN}\$PATH${NC}"
fi

echo -e "  ${GREEN}SUCCESS:${NC} finished ${GREEN}$SCRIPT_NAME${NC} installation"
echo -e "  ${GREEN}NOTE:${NC} the config lives at ${CYAN}~/.config/llama-remote/config.toml${NC} - on first run a default is created there"