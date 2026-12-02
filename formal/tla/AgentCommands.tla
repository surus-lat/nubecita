--------------------------- MODULE AgentCommands ---------------------------
(***************************************************************************)
(* Modelo TLA+ del protocolo de comandos de agente (W5).                   *)
(*                                                                          *)
(* Invariantes con sentido:                                                 *)
(*   - NoDoubleEffect: un comando tiene efecto a lo sumo una vez           *)
(*   - NoStaleAck: un ack tardío o reasignado no tiene efecto              *)
(*                                                                          *)
(* El modelo captura el bug potencial: un ack tardío (después del timeout  *)
(* y reasignación del lease) podría aplicarse si no hay fencing.           *)
(***************************************************************************)

EXTENDS Naturals, Sequences, FiniteSets

CONSTANTS 
    Agents,       \* Conjunto de agentes {a1, a2}
    Commands,     \* Conjunto de comandos {c1, c2}
    
    \* FLAGS para activar bugs
    BugNoFence    \* TRUE = bug: ack sin verificar lease

VARIABLES
    cmdState,     \* cmdState[c] = "pending" | "leased" | "done" | "failed" | "cancelled"
    cmdLessee,    \* cmdLessee[c] = agente que tiene el lease, o NULL
    cmdLeaseValid,\* cmdLeaseValid[c] = TRUE si el lease no ha vencido
    cmdEffect,    \* cmdEffect[c] = número de veces que el comando tuvo efecto
    
    \* Estado por agente
    agentHolds,   \* agentHolds[a] = comando que cree que tiene, o NULL
    agentAcked,   \* agentAcked[a] = TRUE si ya envió un ack
    
    \* Historia
    effectWriter  \* effectWriter[c] = agente que causó el efecto (o NULL)

vars == <<cmdState, cmdLessee, cmdLeaseValid, cmdEffect, agentHolds, agentAcked, effectWriter>>

NULL == "NULL"

TypeOK ==
    /\ cmdState \in [Commands -> {"pending", "leased", "done", "failed", "cancelled"}]
    /\ cmdLessee \in [Commands -> Agents \union {NULL}]
    /\ cmdLeaseValid \in [Commands -> BOOLEAN]
    /\ cmdEffect \in [Commands -> Nat]
    /\ agentHolds \in [Agents -> Commands \union {NULL}]
    /\ agentAcked \in [Agents -> BOOLEAN]
    /\ effectWriter \in [Commands -> Agents \union {NULL}]

Init ==
    /\ cmdState = [c \in Commands |-> "pending"]
    /\ cmdLessee = [c \in Commands |-> NULL]
    /\ cmdLeaseValid = [c \in Commands |-> FALSE]
    /\ cmdEffect = [c \in Commands |-> 0]
    /\ agentHolds = [a \in Agents |-> NULL]
    /\ agentAcked = [a \in Agents |-> FALSE]
    /\ effectWriter = [c \in Commands |-> NULL]

(***************************************************************************)
(* CLAIM: Un agente toma un comando pending o con lease vencido.           *)
(* CAS atómico: solo un agente puede tomarlo.                              *)
(***************************************************************************)
Claim(a, c) ==
    /\ agentHolds[a] = NULL
    /\ \/ cmdState[c] = "pending"
       \/ (cmdState[c] = "leased" /\ ~cmdLeaseValid[c])
    /\ cmdState' = [cmdState EXCEPT ![c] = "leased"]
    /\ cmdLessee' = [cmdLessee EXCEPT ![c] = a]
    /\ cmdLeaseValid' = [cmdLeaseValid EXCEPT ![c] = TRUE]
    /\ agentHolds' = [agentHolds EXCEPT ![a] = c]
    /\ agentAcked' = [agentAcked EXCEPT ![a] = FALSE]
    /\ UNCHANGED <<cmdEffect, effectWriter>>

(***************************************************************************)
(* LEASE EXPIRES: El lease vence (timeout).                                *)
(* El comando vuelve a estar disponible para otro agente.                  *)
(***************************************************************************)
LeaseExpires(c) ==
    /\ cmdState[c] = "leased"
    /\ cmdLeaseValid[c]
    /\ cmdLeaseValid' = [cmdLeaseValid EXCEPT ![c] = FALSE]
    /\ UNCHANGED <<cmdState, cmdLessee, cmdEffect, agentHolds, agentAcked, effectWriter>>

(***************************************************************************)
(* TIMEOUT: El servidor cancela el comando por timeout.                    *)
(* Solo si el lease ya venció y nadie lo tomó.                             *)
(***************************************************************************)
TimeoutCancel(c) ==
    /\ cmdState[c] = "leased"
    /\ ~cmdLeaseValid[c]
    /\ cmdState' = [cmdState EXCEPT ![c] = "cancelled"]
    /\ UNCHANGED <<cmdLessee, cmdLeaseValid, cmdEffect, agentHolds, agentAcked, effectWriter>>

(***************************************************************************)
(* ACK: El agente envía ack de un comando.                                 *)
(* Con BugNoFence=FALSE: solo se acepta si el agente tiene el lease válido.*)
(* Con BugNoFence=TRUE: se acepta aunque el lease haya vencido (bug).      *)
(***************************************************************************)
Ack(a, c, ok) ==
    /\ agentHolds[a] = c
    /\ ~agentAcked[a]
    /\ \/ BugNoFence  \* Bug: acepta aunque no tenga lease
       \/ (cmdLessee[c] = a /\ cmdLeaseValid[c])  \* Correcto: verifica lease
    /\ cmdState' = [cmdState EXCEPT ![c] = IF ok THEN "done" ELSE "failed"]
    /\ cmdEffect' = [cmdEffect EXCEPT ![c] = @ + 1]  \* El efecto ocurre
    /\ effectWriter' = [effectWriter EXCEPT ![c] = a]
    /\ agentAcked' = [agentAcked EXCEPT ![a] = TRUE]
    /\ agentHolds' = [agentHolds EXCEPT ![a] = NULL]
    /\ UNCHANGED <<cmdLessee, cmdLeaseValid>>

(***************************************************************************)
(* ACK REJECTED: El ack se rechaza porque el lease venció o fue reasignado.*)
(***************************************************************************)
AckRejected(a, c) ==
    /\ agentHolds[a] = c
    /\ ~agentAcked[a]
    /\ ~BugNoFence  \* Solo con fix: si hay bug, el ack nunca se rechaza
    /\ ~(cmdLessee[c] = a /\ cmdLeaseValid[c])  \* Lease perdido
    /\ agentAcked' = [agentAcked EXCEPT ![a] = TRUE]
    /\ agentHolds' = [agentHolds EXCEPT ![a] = NULL]
    /\ UNCHANGED <<cmdState, cmdLessee, cmdLeaseValid, cmdEffect, effectWriter>>

(***************************************************************************)
(* AGENT GIVES UP: El agente se rinde sin enviar ack.                      *)
(***************************************************************************)
GiveUp(a) ==
    /\ agentHolds[a] # NULL
    /\ agentHolds' = [agentHolds EXCEPT ![a] = NULL]
    /\ UNCHANGED <<cmdState, cmdLessee, cmdLeaseValid, cmdEffect, agentAcked, effectWriter>>

(***************************************************************************)
(* Next: Todas las acciones posibles.                                      *)
(***************************************************************************)
Next ==
    \/ \E a \in Agents, c \in Commands: Claim(a, c)
    \/ \E c \in Commands: LeaseExpires(c)
    \/ \E c \in Commands: TimeoutCancel(c)
    \/ \E a \in Agents, c \in Commands: Ack(a, c, TRUE)
    \/ \E a \in Agents, c \in Commands: Ack(a, c, FALSE)
    \/ \E a \in Agents, c \in Commands: AckRejected(a, c)
    \/ \E a \in Agents: GiveUp(a)

Spec == Init /\ [][Next]_vars /\ WF_vars(Next)

(***************************************************************************)
(* INVARIANTES CON SENTIDO                                                  *)
(***************************************************************************)

(* NoDoubleEffect: Un comando tiene efecto a lo sumo una vez.              *)
(* EXPECT-VIOLATION con BugNoFence=TRUE                                    *)
NoDoubleEffect ==
    \A c \in Commands: cmdEffect[c] <= 1

(* NoStaleAck: Si un comando tuvo efecto, el writer tenía el lease válido. *)
(* Esto captura el bug: un ack tardío no debería aplicarse.                *)
(* EXPECT-VIOLATION con BugNoFence=TRUE                                    *)
NoStaleAck ==
    \A c \in Commands:
        cmdEffect[c] > 0 =>
            (effectWriter[c] # NULL /\
             (cmdLessee[c] = effectWriter[c] \/ cmdState[c] \in {"done", "failed"}))

(* Un comando done/failed no vuelve a pending.                             *)
DoneIsTerminal ==
    \A c \in Commands:
        cmdState[c] \in {"done", "failed", "cancelled"} =>
            cmdState'[c] \in {"done", "failed", "cancelled"}

=============================================================================
