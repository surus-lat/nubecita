#!/bin/bash
echo "nproc=$(nproc)"
free -g | head -2
df -h / | tail -1
echo "zstd=$(which zstd 2>/dev/null || echo MISSING)"
echo "nvrt=$(which nvidia-container-runtime 2>/dev/null || echo MISSING)"
echo "k3s=$(which k3s 2>/dev/null || echo MISSING)"
echo "kubectl=$(which kubectl 2>/dev/null || echo MISSING)"
ls -d /var/lib/rancher 2>/dev/null || echo "no /var/lib/rancher"
systemctl is-system-running 2>&1
ip -4 addr show | grep inet | grep -v 127.0.0.1