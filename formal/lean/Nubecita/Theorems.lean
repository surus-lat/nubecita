-- Teoremas sobre la máquina de estados de nubecita
-- Estos teoremas verifican propiedades críticas de lifecycle.py

import Nubecita.Generated

namespace Nubecita

-- Teorema 1: Nada vuelve a provisioning
-- Verificamos que ninguna transición tiene provisioning como destino
theorem nothing_goes_to_provisioning :
  transitions.all fun (_, _, to_) => to_ ≠ Status.provisioning := by native_decide

-- Teorema 2: Todo evento se usa (tiene al menos una transición)
theorem all_events_used : ∀ e : Event, eventUsed e := by
  intro e
  cases e <;> native_decide

-- Teorema 3: deleted y failed son terminales
theorem deleted_failed_terminal :
  Status.deleted ∈ terminal ∧ Status.failed ∈ terminal := by
  simp [terminal]

-- Teorema 4: Todo estado activo puede alcanzar un terminal
theorem active_reaches_terminal :
  canReachTerminal Status.provisioning ∧
  canReachTerminal Status.running ∧
  canReachTerminal Status.stopped ∧
  canReachTerminal Status.deleting := by
  native_decide

-- Teorema 5: Los terminales (excepto las transiciones documentadas) no tienen salidas normales
-- deleted: solo cleanup_failed lo saca
-- failed: solo force_delete lo saca
theorem terminal_deleted_only_cleanup :
  transitions.all fun (ev, from_, _) =>
    from_ = Status.deleted → ev = Event.cleanup_failed := by native_decide

theorem terminal_failed_only_force :
  transitions.all fun (ev, from_, _) =>
    from_ = Status.failed → ev = Event.force_delete := by native_decide

-- Teorema 6: provision_ok lleva a running (no a otro estado)
-- Detecta mutación: provision_ok -> failed
theorem provision_ok_goes_to_running :
  transitionTo Event.provision_ok Status.provisioning = some Status.running := by native_decide

-- Teorema 7: cleanup_failed lleva a deleting (no a running)
-- Detecta mutación: cleanup_failed -> running
theorem cleanup_failed_goes_to_deleting :
  transitionTo Event.cleanup_failed Status.deleted = some Status.deleting := by native_decide

-- Teorema 8: Verificación de caminos específicos
-- start desde stopped lleva a running
theorem start_from_stopped :
  transitionTo Event.start Status.stopped = some Status.running := by native_decide

-- stop desde running lleva a stopped
theorem stop_from_running :
  transitionTo Event.stop Status.running = some Status.stopped := by native_decide

end Nubecita
