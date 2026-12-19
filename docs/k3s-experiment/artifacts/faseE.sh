#!/bin/bash
L=/root/k3s-exp/tiempos.log
echo "FASE_E_INICIO $(date +%s.%N)" >> $L
OK=0
for TAG in v0.17.3 v0.16.2 v0.15.0 v0.14.5; do
  code=$(curl -s -o /root/k3s-exp/dp.yml -w "%{http_code}" "https://raw.githubusercontent.com/NVIDIA/k8s-device-plugin/$TAG/deployments/static/nvidia-device-plugin.yml")
  if [ "$code" = "200" ]; then echo "FASE_E_MANIFEST_OK tag=$TAG $(date +%s.%N)" >> $L; OK=1; break; fi
done
if [ $OK -ne 1 ]; then echo "FASE_E_MANIFEST_FAIL $(date +%s.%N)" >> $L; echo E_DONE >> /root/k3s-exp/faseE.marker; exit 1; fi
k3s kubectl apply -f /root/k3s-exp/dp.yml >> $L 2>&1
echo "FASE_E_APPLIED $(date +%s.%N)" >> $L
DS=$(k3s kubectl -n kube-system get ds --no-headers 2>/dev/null | awk '/nvidia-device-plugin/{print $1}' | head -n1)
echo "FASE_E_DS=$DS $(date +%s.%N)" >> $L
k3s kubectl -n kube-system patch ds "$DS" --type=strategic -p '{"spec":{"template":{"spec":{"runtimeClassName":"nvidia","containers":[{"name":"nvidia-device-plugin-ctr","env":[{"name":"NVIDIA_VISIBLE_DEVICES","value":"all"}]}]}}}}' >> $L 2>&1
for i in $(seq 1 48); do
  G=$(k3s kubectl get node gpu-template -o jsonpath='{.status.allocatable.nvidia\.com/gpu}' 2>/dev/null)
  if [ -n "$G" ] && [ "$G" != "0" ]; then echo "FASE_E_GPU_ADVERTISED gpus=$G $(date +%s.%N)" >> $L; break; fi
  sleep 5
done
k3s kubectl -n kube-system get pods --no-headers 2>/dev/null | grep -i nvidia >> $L 2>&1
k3s kubectl describe node gpu-template 2>/dev/null | sed -n '/Allocatable/,/^Systems/p' >> $L 2>&1
echo "FASE_E_FIN $(date +%s.%N)" >> $L
echo E_DONE >> /root/k3s-exp/faseE.marker