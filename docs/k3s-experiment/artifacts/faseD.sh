#!/bin/bash
L=/root/k3s-exp/tiempos.log
echo "FASE_D_INICIO $(date +%s.%N)" >> $L
df -h / | tail -n1 >> $L
( docker save nubecita/basalt-qwen4-35b:0.2 | k3s ctr -n k8s.io images import - ) > /root/k3s-exp/faseD_import.log 2>&1
rc=$?
echo "FASE_D_IMPORT_FIN rc=$rc $(date +%s.%N)" >> $L
if [ $rc -eq 0 ]; then
  k3s ctr -n k8s.io images tag nubecita/basalt-qwen4-35b:0.2 docker.io/nubecita/basalt-qwen4-35b:0.2 >> $L 2>&1
  k3s ctr -n k8s.io images ls | grep -i basalt >> $L 2>&1
fi
df -h / | tail -n1 >> $L
echo "FASE_D_FIN $(date +%s.%N)" >> $L
echo D_DONE >> /root/k3s-exp/faseD.marker