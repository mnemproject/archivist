#!/bin/bash
set -euxo pipefail
export DEBIAN_FRONTEND=noninteractive
apt-get update
apt-get install -y build-essential clang libclang-dev llvm protobuf-compiler \
  git curl pkg-config libssl-dev cmake make jq unzip
# Rust toolchain for the build user (ubuntu)
sudo -u ubuntu bash -c '
  set -eux
  curl --proto "=https" --tlsv1.2 -sSf https://sh.rustup.rs | sh -s -- -y --default-toolchain stable
  source $HOME/.cargo/env
  rustup default stable
  rustup target add wasm32-unknown-unknown
  rustup component add rust-src
  rustup toolchain install stable --component rust-src
'
touch /var/log/metarium-toolchain-ready
