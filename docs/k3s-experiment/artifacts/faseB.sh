#!/bin/bash
L=/root/k3s-exp/tiempos.log
echo "FASE_B_INICIO $(date +%s.%N)" >> $L
curl -sfL https://get.k3s.io | INSTALL_K3S_EXEC='--write-kubeconfig-mode 644 --disable=traefik' sh - > /root/k3s-exp/faseB_install.log 2>&1
echo "FASE_B_INSTALL_FIN rc=$? $(date +%s.%N)" >> $L
ls -la /usr/local/bin/k3s >> $L 2>&1
echo "FASE_B_BIN_LISTO $(date +%s.%N)" >> $L
for i in $(seq 1 90); do
  if k3s kubectl get nodes --no-headers 2>/dev/null | awk '{print $2}' | grep -qx Ready; then
    echo "FASE_B_NODE_READY $(date +%s.%N)" >> $L
    k3s kubectl get nodes -o wide >> $L 2>&1
    break
  fi
  sleep 5
done
echo "FASE_B_FIN $(date +%s.%N)" >> $L
echo B_DONE >> /root/k3s-exp/faseB.marker