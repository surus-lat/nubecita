#!/bin/bash
L=/root/k3s-exp/tiempos.log
D=/var/lib/rancher/k3s/agent/etc/containerd
echo "FASE_C_INICIO $(date +%s.%N)" >> $L
cp $D/config.toml $D/config.toml.bak-previo
cp $D/config.toml $D/config-template.toml
python3 - <<'PYEOF'
p='/var/lib/rancher/k3s/agent/etc/containerd/config-template.toml'
s=open(p).read()
anchor='[plugins."io.containerd.grpc.v1.cri".containerd]\n'
ins='  default_runtime_name = "nvidia"\n'
if 'default_runtime_name' not in s:
    i=s.index(anchor)+len(anchor)
    s=s[:i]+ins+s[i:]
open(p,'w').write(s)
print("template patched OK")
PYEOF
grep -n "default_runtime_name\|BinaryName" $D/config-template.toml >> $L 2>&1
systemctl restart k3s
echo "FASE_C_RESTART $(date +%s.%N)" >> $L
for i in $(seq 1 60); do
  if k3s kubectl get nodes --no-headers 2>/dev/null | awk '{print $2}' | grep -qx Ready; then echo "FASE_C_NODE_READY $(date +%s.%N)" >> $L; break; fi
  sleep 5
done
cat > /root/k3s-exp/smoke.yaml <<'YEOF'
apiVersion: v1
kind: Pod
metadata:
  name: gp-smoke
spec:
  restartPolicy: Never
  containers:
  - name: sm
    image: debian:bookworm-slim
    command: ["/bin/sh","-c","nvidia-smi -L; echo SMOKE_RC=$?; sleep 3600"]
    env:
    - name: NVIDIA_VISIBLE_DEVICES
      value: "all"
YEOF
k3s kubectl apply -f /root/k3s-exp/smoke.yaml >> $L 2>&1
for i in $(seq 1 36); do
  st=$(k3s kubectl get pod gp-smoke -o jsonpath='{.status.phase}' 2>/dev/null)
  [ "$st" = "Running" ] && break
  sleep 5
done
logs=$(k3s kubectl logs gp-smoke 2>&1 | head -n 5 | tr '\n' '|')
echo "FASE_C_SMOKE $(date +%s.%N) phase=$st logs=$logs" >> $L
k3s kubectl delete pod gp-smoke --wait=false >> $L 2>&1
echo "FASE_C_FIN $(date +%s.%N)" >> $L
echo C_DONE >> /root/k3s-exp/faseC.marker