-- Auto-generated from lifecycle.py by scripts/export_state_tables.py
-- DO NOT EDIT MANUALLY

namespace Nubecita

-- Estados posibles de un recurso
inductive Status where
  | provisioning
  | running
  | stopped
  | paused
  | deleting
  | deleted
  | failed
  deriving DecidableEq, Repr

-- Eventos que disparan transiciones
inductive Event where
  | provision_ok
  | provision_fail
  | start
  | stop
  | billing_stop
  | suspend
  | resume
  | delete_request
  | delete_complete
  | force_delete
  | gone_from_backend
  | cleanup_failed
  | peer_lost
  deriving DecidableEq, Repr

-- Tabla de transiciones: (evento, estado_origen) -> estado_destino
def transitions : List (Event × Status × Status) := [
  (Event.billing_stop, Status.running, Status.stopped),
  (Event.cleanup_failed, Status.deleted, Status.deleting),
  (Event.delete_complete, Status.deleting, Status.deleted),
  (Event.delete_request, Status.paused, Status.deleting),
  (Event.delete_request, Status.provisioning, Status.deleting),
  (Event.delete_request, Status.running, Status.deleting),
  (Event.delete_request, Status.stopped, Status.deleting),
  (Event.force_delete, Status.deleting, Status.deleted),
  (Event.force_delete, Status.failed, Status.deleted),
  (Event.force_delete, Status.paused, Status.deleted),
  (Event.force_delete, Status.provisioning, Status.deleted),
  (Event.force_delete, Status.running, Status.deleted),
  (Event.force_delete, Status.stopped, Status.deleted),
  (Event.gone_from_backend, Status.running, Status.deleted),
  (Event.peer_lost, Status.paused, Status.failed),
  (Event.peer_lost, Status.provisioning, Status.failed),
  (Event.peer_lost, Status.running, Status.failed),
  (Event.peer_lost, Status.stopped, Status.failed),
  (Event.provision_fail, Status.provisioning, Status.failed),
  (Event.provision_ok, Status.provisioning, Status.running),
  (Event.resume, Status.paused, Status.running),
  (Event.start, Status.stopped, Status.running),
  (Event.stop, Status.running, Status.stopped),
  (Event.suspend, Status.running, Status.paused)
]

-- Conjuntos con nombre
def terminal : List Status := [Status.deleted, Status.failed]
def live_for_quota : List Status := [Status.paused, Status.provisioning, Status.running]
def occupies_node : List Status := [Status.deleting, Status.paused, Status.provisioning, Status.running, Status.stopped]
def billable : List Status := [Status.running]
def ssh_reachable : List Status := [Status.provisioning, Status.running, Status.stopped]

-- Función de transición
def transitionTo (e : Event) (s : Status) : Option Status :=
  transitions.findSome? fun (ev, from_, to_) =>
    if ev == e && from_ == s then some to_ else none

-- ¿El estado tiene salida?
def hasExit (s : Status) : Bool :=
  transitions.any fun (_, from_, _) => from_ == s

-- ¿El evento se usa?
def eventUsed (e : Event) : Bool :=
  transitions.any fun (ev, _, _) => ev == e

-- ¿Puede alcanzar un terminal?
partial def canReachTerminal (s : Status) (visited : List Status := []) : Bool :=
  if terminal.contains s then true
  else if visited.contains s then false
  else
    let next := transitions.filterMap fun (_, from_, to_) =>
      if from_ == s then some to_ else none
    next.any (canReachTerminal · (s :: visited))

end Nubecita
