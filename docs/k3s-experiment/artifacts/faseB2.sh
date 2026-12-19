#!/bin/bash
L=/root/k3s-exp/tiempos.log
try_version() {
  V=$1
  code=$(curl -s -o /dev/null -w "%{http_code}" -IL "https://github.com/k3s-io/k3s/releases/download/$V/k3s")
  if [ "$code" != "200" ]; then echo "FASE_B_TRY_SKIP version=$V http=$code $(date +%s.%N)" >> $L; return 1; fi
  echo "FASE_B_TRY_INICIO version=$V $(date +%s.%N)" >> $L
  /usr/local/bin/k3s-uninstall.sh >/root/k3s-exp/faseB_uninstall.log 2>&1
  curl -sfL https://get.k3s.io | INSTALL_K3S_VERSION="$V" INSTALL_K3S_EXEC='--write-kubeconfig-mode 644 --disable=traefik' sh - > /root/k3s-exp/faseB_install2.log 2>&1
  rc=$?
  echo "FASE_B_INSTALL2_FIN rc=$rc version=$V $(date +%s.%N)" >> $L
  if [ $rc -ne 0 ] || [ ! -x /usr/local/bin/k3s ]; then echo "FASE_B_INSTALL_FAIL version=$V $(date +%s.%N)" >> $L; return 1; fi
  for i in $(seq 1 48); do
    if k3s kubectl get nodes --no-headers 2>/dev/null | awk '{print $2}' | grep -qx Ready; then
      echo "FASE_B_NODE_READY version=$V $(date +%s.%N)" >> $L
      k3s kubectl get nodes -o wide >> $L 2>&1
      return 0
    fi
    if journalctl -u k3s --no-pager -n 8 2>/dev/null | grep -q "cgroup v1"; then
      echo "FASE_B_CGROUP_V1_FAIL version=$V $(date +%s.%N)" >> $L
      return 1
    fi
    if ! systemctl is-active k3s >/dev/null 2>&1 && journalctl -u k3s --no-pager -n 30 2>/dev/null | grep -q "Fatal\|fatal\|FAIL"; then
      echo "FASE_B_OTHER_FAIL version=$V $(date +%s.%N)" >> $L
      journalctl -u k3s --no-pager -n 10 2>/dev/null | tail -n 6 >> $L
      return 1
    fi
    sleep 5
  done
  echo "FASE_B_NODE_TIMEOUT version=$V $(date +%s.%N)" >> $L
  return 1
}
for V in v1.31.4+k3s1 v1.30.6+k3s1 v1.29.8+k3s1 v1.28.12+k3s1; do
  if try_version "$V"; then echo "$V" > /root/k3s-exp/k3s_version.txt; echo "K3S_OK $V"; break; fi
done
echo "FASE_B_FIN $(date +%s.%N)" >> $L
echo B2_DONE >> /root/k3s-exp/faseB.marker