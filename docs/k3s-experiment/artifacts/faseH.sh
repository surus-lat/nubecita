#!/bin/bash
L=/root/k3s-exp/tiempos.log
echo "FASE_H_INICIO $(date +%s.%N)" >> $L
k3s kubectl -n k3s-exp scale deploy basalt-engine --replicas=0 >> $L 2>&1
echo "FASE_H_SCALE0 $(date +%s.%N)" >> $L
P=1; M=99999
for i in $(seq 1 60); do
  P=$(k3s kubectl -n k3s-exp get pods --no-headers 2>/dev/null | grep -c basalt-engine)
  M=$(nvidia-smi --query-gpu=memory.used --format=csv,noheader | awk "{print \$1}" | tr -d " ")
  if [ "$P" = "0" ] && [ "$M" -lt 1000 ] 2>/dev/null; then break; fi
  sleep 3
done
echo "FASE_H_POD_GONE pods=$P memMiB=$M $(date +%s.%N)" >> $L
docker update --restart=always nubecita-ai-engine >> $L 2>&1
docker start nubecita-ai-engine >> $L 2>&1
echo "FASE_H_DOCKER_START $(date +%s.%N)" >> $L
for i in $(seq 1 100); do
  C=$(curl -s -o /dev/null -w "%{http_code}" --max-time 5 http://127.0.0.1:8830/v1/models)
  if [ "$C" = "200" ]; then echo "FASE_H_DOCKER_FIRST_200 $(date +%s.%N)" >> $L; break; fi
  sleep 5
done
for i in $(seq 1 90); do
  st=$(curl -s --max-time 5 http://127.0.0.1:8830/v1/models | python3 -c "import json,sys; print(json.load(sys.stdin)['data'][0]['status']['value'])" 2>/dev/null)
  if [ "$st" = "loaded" ]; then echo "FASE_H_DOCKER_LOADED $(date +%s.%N)" >> $L; break; fi
  sleep 5
done
docker ps --format "{{.Names}} {{.Status}}" >> $L 2>&1
nvidia-smi --query-gpu=memory.used --format=csv,noheader >> $L 2>&1
echo "FASE_H_FIN $(date +%s.%N)" >> $L
echo H_DONE >> /root/k3s-exp/faseH.marker
