#!/bin/bash
L=/root/k3s-exp/tiempos.log
echo "FASE_F_INICIO $(date +%s.%N)" >> $L
k3s kubectl create namespace k3s-exp --dry-run=client -o yaml 2>/dev/null | k3s kubectl apply -f - >> $L 2>&1
G=$(k3s kubectl get node gpu-template -o jsonpath='{.status.allocatable.nvidia\.com/gpu}' 2>/dev/null)
echo "FASE_F_GPU_RESOURCE=$G $(date +%s.%N)" >> $L
cat > /root/k3s-exp/engine.yaml <<YEOF
apiVersion: apps/v1
kind: Deployment
metadata:
  name: basalt-engine
  namespace: k3s-exp
spec:
  replicas: 1
  selector:
    matchLabels: {app: basalt-engine}
  template:
    metadata:
      labels: {app: basalt-engine}
    spec:
      runtimeClassName: nvidia
      hostNetwork: true
      containers:
      - name: engine
        image: nubecita/basalt-qwen4-35b:0.2
        imagePullPolicy: IfNotPresent
        workingDir: /root/Basalt-Ampere
        command: ["/root/Basalt-Ampere/.venv-conv/bin/python","-m","serve.server","--model","/models/Qwen4-35B-A3B-abliterated.basalt","--engine-bin","/root/Basalt-Ampere/bin/basalt","--gpu","0","--port","8830","--host","0.0.0.0","--max-context","262144","--max-running","3","--kv","int8","--ple-io","ram"]
        env:
        - name: LD_LIBRARY_PATH
          value: /opt/compat-lib
        - name: PYTHONUNBUFFERED
          value: "1"
        - name: HOME
          value: /root
        - name: NVIDIA_VISIBLE_DEVICES
          value: "all"
        ports:
        - containerPort: 8830
YEOF
MODE=fallback-visible-all
if [ -n "$G" ] && [ "$G" != "0" ]; then
  cat >> /root/k3s-exp/engine.yaml <<YEOF2
        resources:
          limits:
            nvidia.com/gpu: "1"
YEOF2
  MODE=device-plugin
fi
echo "FASE_F_MODE=$MODE $(date +%s.%N)" >> $L
k3s kubectl apply -f /root/k3s-exp/engine.yaml >> $L 2>&1
echo "FASE_F_APPLIED $(date +%s.%N)" >> $L
sleep 2
POD=$(k3s kubectl -n k3s-exp get pods -l app=basalt-engine -o name 2>/dev/null | head -n1)
echo "FASE_F_POD=$POD $(date +%s.%N)" >> $L
for i in $(seq 1 60); do
  N=$(k3s kubectl -n k3s-exp get "$POD" -o jsonpath='{.spec.nodeName}' 2>/dev/null)
  if [ -n "$N" ]; then echo "FASE_F_SCHEDULED node=$N $(date +%s.%N)" >> $L; break; fi
  sleep 2
done
for i in $(seq 1 120); do
  R=$(k3s kubectl -n k3s-exp get "$POD" -o jsonpath='{.status.containerStatuses[0].state.running.startedAt}' 2>/dev/null)
  if [ -n "$R" ]; then echo "FASE_F_CONTAINER_RUNNING startedAt=$R $(date +%s.%N)" >> $L; break; fi
  sleep 5
done
FIRST=0
for i in $(seq 1 150); do
  C=$(curl -s -o /root/k3s-exp/models_resp.json -w "%{http_code}" --max-time 5 http://127.0.0.1:8830/v1/models)
  if [ "$C" = "200" ]; then
    echo "FASE_F_FIRST_200 $(date +%s.%N)" >> $L
    { echo "--- models_resp:"; head -c 400 /root/k3s-exp/models_resp.json; echo; } >> $L
    FIRST=1; break
  fi
  sleep 4
done
if [ $FIRST -eq 0 ]; then echo "FASE_F_FIRST_200_TIMEOUT $(date +%s.%N)" >> $L; k3s kubectl -n k3s-exp describe "$POD" 2>/dev/null | tail -n 15 >> $L; fi
nvidia-smi --query-gpu=memory.used --format=csv,noheader >> $L 2>&1
echo "FASE_F_FIN $(date +%s.%N)" >> $L
echo F_DONE >> /root/k3s-exp/faseF.marker