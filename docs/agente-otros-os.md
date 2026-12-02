# Agente nubecita en otros sistemas operativos

Este documento describe cómo implementar el agente en Windows y macOS.
**Estado: NO implementado / NO verificado.**

## Windows (Hyper-V)

### Mapeo de operaciones

| Operación | Comando PowerShell |
|-----------|-------------------|
| create | `New-VM -Name $name -MemoryStartupBytes ${ram}MB -NewVHDPath $disk -NewVHDSizeBytes ${size}GB -Generation 2` + `Set-VMProcessor -VMName $name -Count $cpu` + cloud-init via ISO |
| start | `Start-VM -Name $name` |
| stop | `Stop-VM -Name $name -Force` |
| delete | `Remove-VM -Name $name -Force; Remove-Item $vhdPath` |
| status | `Get-VM -Name $name | Select State` |
| inventory | `Get-VM | Select Name, State` |

### Cloud-init en Hyper-V

1. Crear ISO con `meta-data` y `user-data`
2. Montar el ISO como DVD en la VM

### GPUs (NVIDIA en Windows)

- GPU Partitioning (GPU-P) requiere Hyper-V 2019+
- Discrete Device Assignment (DDA) solo en Server

## macOS (Lima)

### Mapeo de operaciones

| Operación | Comando |
|-----------|---------|
| create | `limactl create --name=$name --cpus=$cpu --memory=${ram}MiB --disk=${disk}GiB template.yaml` |
| start | `limactl start $name` |
| stop | `limactl stop $name` |
| delete | `limactl delete $name` |
| status | `limactl list --json | jq '.[] | select(.name=="$name") | .status'` |
| inventory | `limactl list --json` |

### Template de Lima

```yaml
# template.yaml
images:
  - location: "https://cloud-images.ubuntu.com/releases/24.04/release/ubuntu-24.04-server-cloudimg-amd64.img"
    arch: "x86_64"
mounts: []
ssh:
  loadDotSSHPubKeys: true
```

### Limitaciones en macOS

- No hay soporte de GPU passthrough en Virtualization.framework
- Lima usa QEMU o vz (Virtualization.framework)

## Implementación pendiente

1. Crear `WindowsRuntime` en `agent/nubecita_agent.py`
2. Crear `LimaRuntime` en `agent/nubecita_agent.py`
3. Detectar OS y elegir runtime automáticamente
4. Tests con VMs reales (manuales, no CI)

## Estado

- **Windows:** NO implementado
- **macOS:** NO implementado
- **Linux KVM:** Implementado (`QemuRuntime`)
- **Linux Fake:** Implementado (`FakeRuntime`)
