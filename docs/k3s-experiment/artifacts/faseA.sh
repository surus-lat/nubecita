#!/bin/bash
L=/root/k3s-exp/tiempos.log
mkdir -p /root/k3s-exp
touch $L
ts(){ date +%s.%N; }
echo "FASE_A_INICIO $(ts)" >> $L
HTTP=$(curl -s -o /dev/null -w "%{http_code}" --max-time 10 http://127.0.0.1:8830/v1/models)
echo "PRE_STOP_HTTP=$HTTP" >> $L
SS=$(ts)
docker stop nubecita-ai-engine 2>>$L
SE=$(ts)
echo "FASE_A_STOP_FIN $(ts) duracion_s=$(awk -v a=$SS -v b=$SE 'BEGIN{printf \"%.1f\", b-a}')" >> $L
USED=99999
for i in $(seq 1 60); do
  USED=$(nvidia-smi --query-gpu=memory.used --format=csv,noheader,nounits)
  [ "$USED" -lt 1000 ] && break
  sleep 2
done
echo "FASE_A_GPU_LIBRE $(ts) used_MiB=${USED}" >> $L
docker ps -a --format "{{.Names}} {{.Status}}" >> $L
echo "FASE_A_FIN $(ts)" >> $L
cat $L