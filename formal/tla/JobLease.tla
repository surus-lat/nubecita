--------------------------- MODULE JobLease ---------------------------
(***************************************************************************)
(* Modelo TLA+ del protocolo de leases para jobs de provisioning (W3).     *)
(*                                                                          *)
(* Este modelo captura el bug H1: un worker zombie que perdió el lease      *)
(* puede seguir escribiendo el resultado si no hay fence.                   *)
(*                                                                          *)
(* Variables por worker:                                                    *)
(*   - believes[w]: cree que tiene el job                                  *)
(*   - executing[w]: está ejecutando el provisioning                       *)
(*   - wrote[w]: escribió el resultado final                               *)
(*                                                                          *)
(* Invariantes con sentido:                                                 *)
(*   - NoZombieWrite: quien escribió era el holder vigente                 *)
(*   - AtMostOneWrite: el resultado se escribe una vez                     *)
(*   - DoneIsTerminal: 'done' no vuelve a correr                           *)
(***************************************************************************)

EXTENDS Naturals, Sequences, FiniteSets

CONSTANTS 
    Workers,      \* Conjunto de workers {w1, w2}
    MaxAttempts,  \* Máximo de intentos antes de failed
    
    \* H4: FLAGS para activar bugs (una spec, no 3 copiadas)
    BugNoFence,   \* TRUE = bug H1: escribe sin verificar lease
    BugNoCAS      \* TRUE = bug NoCAS: claim en dos pasos

VARIABLES
    jobState,     \* "queued" | "running" | "done" | "failed"
    jobOwner,     \* Worker que tiene el lease, o NULL
    leaseValid,   \* TRUE si el lease actual no ha vencido
    attempts,     \* Contador de intentos

    \* Estado por worker
    believes,     \* believes[w] = TRUE si w cree que tiene el job
    executing,    \* executing[w] = TRUE si w está ejecutando provisioning
    wrote,        \* wrote[w] = TRUE si w escribió el resultado
    stalled,      \* stalled[w] = TRUE si w tiene heartbeat congelado
    alive,        \* alive[w] = TRUE si w está vivo (no crashed)
    
    \* Para bug NoCAS
    pendingClaim, \* Conjunto de workers que leyeron "queued" pero no escribieron
    
    \* Historia para invariantes
    writer        \* Último worker que escribió el resultado (o NULL)

vars == <<jobState, jobOwner, leaseValid, attempts, believes, executing, wrote, stalled, alive, pendingClaim, writer>>

NULL == "NULL"

TypeOK ==
    /\ jobState \in {"queued", "running", "done", "failed"}
    /\ jobOwner \in Workers \union {NULL}
    /\ leaseValid \in BOOLEAN
    /\ attempts \in 0..(MaxAttempts+2)
    /\ believes \in [Workers -> BOOLEAN]
    /\ executing \in [Workers -> BOOLEAN]
    /\ wrote \in [Workers -> BOOLEAN]
    /\ stalled \in [Workers -> BOOLEAN]
    /\ alive \in [Workers -> BOOLEAN]
    /\ pendingClaim \in SUBSET Workers
    /\ writer \in Workers \union {NULL}

Init ==
    /\ jobState = "queued"
    /\ jobOwner = NULL
    /\ leaseValid = FALSE
    /\ attempts = 0
    /\ believes = [w \in Workers |-> FALSE]
    /\ executing = [w \in Workers |-> FALSE]
    /\ wrote = [w \in Workers |-> FALSE]
    /\ stalled = [w \in Workers |-> FALSE]
    /\ alive = [w \in Workers |-> TRUE]
    /\ pendingClaim = {}
    /\ writer = NULL

(***************************************************************************)
(* CLAIM: Toma un job "queued" o "running" con lease vencido.             *)
(* Con BugNoCAS=TRUE, se divide en ClaimRead/ClaimWrite (no atómico).     *)
(***************************************************************************)

\* Claim atómico (CAS correcto)
\* H1: Al reclamar, el worker anterior pierde la ejecución (provision_task cancelada)
\* Con BugNoFence: NO se cancela la ejecución del anterior (zombie sigue)
ClaimAtomic(w) ==
    /\ ~BugNoCAS
    /\ alive[w]
    /\ attempts < MaxAttempts + 2
    /\ \/ (jobState = "queued")
       \/ (jobState = "running" /\ ~leaseValid)
    /\ jobState' = "running"
    /\ jobOwner' = w
    /\ leaseValid' = TRUE
    /\ attempts' = attempts + 1
    \* H1 Fixed: resetear believes y executing de todos
    \* BugNoFence: NO resetear, el zombie sigue creyendo/ejecutando
    /\ believes' = IF BugNoFence
                   THEN [believes EXCEPT ![w] = TRUE]  \* BUG: no resetea otros
                   ELSE [x \in Workers |-> IF x = w THEN TRUE ELSE FALSE]
    /\ executing' = IF BugNoFence
                    THEN executing  \* BUG: no cancela ejecución del anterior
                    ELSE [x \in Workers |-> FALSE]
    /\ stalled' = [stalled EXCEPT ![w] = FALSE]
    /\ UNCHANGED <<wrote, alive, pendingClaim, writer>>

\* Bug NoCAS: paso 1 - leer que está disponible
ClaimRead(w) ==
    /\ BugNoCAS
    /\ alive[w]
    /\ \/ (jobState = "queued")
       \/ (jobState = "running" /\ ~leaseValid)
    /\ w \notin pendingClaim
    /\ pendingClaim' = pendingClaim \union {w}
    /\ UNCHANGED <<jobState, jobOwner, leaseValid, attempts, believes, executing, wrote, stalled, alive, writer>>

\* Bug NoCAS: paso 2 - escribir el claim (sin re-verificar)
\* Este es el bug: no cancela la ejecución del anterior, permitiendo doble ejecución
ClaimWrite(w) ==
    /\ BugNoCAS
    /\ alive[w]
    /\ w \in pendingClaim
    /\ attempts < MaxAttempts + 2
    /\ jobState' = "running"
    /\ jobOwner' = w
    /\ leaseValid' = TRUE
    /\ attempts' = attempts + 1
    /\ believes' = [believes EXCEPT ![w] = TRUE]  \* BUG: no resetea believes de otros
    /\ stalled' = [stalled EXCEPT ![w] = FALSE]
    /\ pendingClaim' = pendingClaim \ {w}
    /\ UNCHANGED <<executing, wrote, alive, writer>>

(***************************************************************************)
(* RENEW: Renueva el lease si el owner actual lo tiene.                    *)
(***************************************************************************)
Renew(w) ==
    /\ alive[w]
    /\ ~stalled[w]
    /\ believes[w]
    /\ jobOwner = w
    /\ leaseValid' = TRUE
    /\ UNCHANGED <<jobState, jobOwner, attempts, believes, executing, wrote, stalled, alive, pendingClaim, writer>>

(***************************************************************************)
(* RENEW FAILS: El owner intenta renovar pero ya perdió el lease.          *)
(* En el código real, esto cancela la provisión.                           *)
(***************************************************************************)
RenewFails(w) ==
    /\ alive[w]
    /\ believes[w]
    /\ jobOwner = w
    /\ ~leaseValid
    \* El worker detecta que perdió el lease y deja de creer que lo tiene
    /\ believes' = [believes EXCEPT ![w] = FALSE]
    /\ executing' = [executing EXCEPT ![w] = FALSE]
    /\ UNCHANGED <<jobState, jobOwner, leaseValid, attempts, wrote, stalled, alive, pendingClaim, writer>>

(***************************************************************************)
(* START EXECUTING: El worker empieza a ejecutar el provisioning.          *)
(***************************************************************************)
StartExecuting(w) ==
    /\ alive[w]
    /\ believes[w]
    /\ ~executing[w]
    /\ ~wrote[w]
    /\ jobState = "running"
    /\ executing' = [executing EXCEPT ![w] = TRUE]
    /\ UNCHANGED <<jobState, jobOwner, leaseValid, attempts, believes, wrote, stalled, alive, pendingClaim, writer>>

(***************************************************************************)
(* BLIND WRITE: El worker escribe el resultado.                            *)
(* Con BugNoFence=TRUE, escribe aunque haya perdido el lease.             *)
(* Con BugNoFence=FALSE, solo escribe si aún tiene el lease (fence).      *)
(***************************************************************************)
BlindWrite(w) ==
    /\ alive[w]
    /\ believes[w]
    /\ executing[w]
    /\ ~wrote[w]
    /\ jobState = "running"
    \* Sin fence: escribe aunque no tenga el lease
    /\ \/ BugNoFence
       \* Con fence: solo escribe si aún tiene el lease
       \/ (jobOwner = w /\ leaseValid)
    /\ wrote' = [wrote EXCEPT ![w] = TRUE]
    /\ executing' = [executing EXCEPT ![w] = FALSE]
    /\ believes' = [believes EXCEPT ![w] = FALSE]
    /\ writer' = w
    /\ jobState' = "done"
    /\ UNCHANGED <<jobOwner, leaseValid, attempts, stalled, alive, pendingClaim>>

(***************************************************************************)
(* FINISH FAILED: El worker marca el job como fallido (tras un error).     *)
(***************************************************************************)
FinishFailed(w) ==
    /\ alive[w]
    /\ believes[w]
    /\ executing[w]
    \* Con fence: solo si aún tiene el lease
    /\ \/ BugNoFence
       \/ (jobOwner = w /\ leaseValid)
    /\ wrote' = [wrote EXCEPT ![w] = TRUE]
    /\ executing' = [executing EXCEPT ![w] = FALSE]
    /\ believes' = [believes EXCEPT ![w] = FALSE]
    /\ writer' = w
    /\ jobState' = "failed"
    /\ UNCHANGED <<jobOwner, leaseValid, attempts, stalled, alive, pendingClaim>>

(***************************************************************************)
(* MAX ATTEMPTS: Al superar MaxAttempts, el job pasa a failed.             *)
(***************************************************************************)
MaxAttemptsExceeded ==
    /\ jobState = "running"
    /\ attempts > MaxAttempts
    /\ jobState' = "failed"
    /\ UNCHANGED <<jobOwner, leaseValid, attempts, believes, executing, wrote, stalled, alive, pendingClaim, writer>>

(***************************************************************************)
(* STALL: El worker está vivo pero su heartbeat se congela.                *)
(***************************************************************************)
Stall(w) ==
    /\ alive[w]
    /\ ~stalled[w]
    /\ believes[w]
    /\ stalled' = [stalled EXCEPT ![w] = TRUE]
    /\ UNCHANGED <<jobState, jobOwner, leaseValid, attempts, believes, executing, wrote, alive, pendingClaim, writer>>

(***************************************************************************)
(* LEASE EXPIRES: El lease vence (timeout o stall).                        *)
(* En el modelo, puede expirar en cualquier momento para simular timeout.  *)
(***************************************************************************)
LeaseExpires(w) ==
    /\ jobOwner = w
    /\ leaseValid
    /\ leaseValid' = FALSE
    /\ UNCHANGED <<jobState, jobOwner, attempts, believes, executing, wrote, stalled, alive, pendingClaim, writer>>

(***************************************************************************)
(* CRASH: El worker muere (desaparece).                                    *)
(***************************************************************************)
Crash(w) ==
    /\ alive[w]
    /\ alive' = [alive EXCEPT ![w] = FALSE]
    /\ leaseValid' = IF jobOwner = w THEN FALSE ELSE leaseValid
    /\ pendingClaim' = pendingClaim \ {w}
    /\ believes' = [believes EXCEPT ![w] = FALSE]
    /\ executing' = [executing EXCEPT ![w] = FALSE]
    /\ UNCHANGED <<jobState, jobOwner, attempts, wrote, stalled, writer>>

(***************************************************************************)
(* RECOVERY: Un worker muerto vuelve a la vida.                            *)
(***************************************************************************)
Recovery(w) ==
    /\ ~alive[w]
    /\ alive' = [alive EXCEPT ![w] = TRUE]
    /\ stalled' = [stalled EXCEPT ![w] = FALSE]
    /\ UNCHANGED <<jobState, jobOwner, leaseValid, attempts, believes, executing, wrote, pendingClaim, writer>>

(***************************************************************************)
(* ABORT: Worker que cree que tiene el job aborta sin escribir.            *)
(***************************************************************************)
Abort(w) ==
    /\ alive[w]
    /\ believes[w]
    /\ executing[w]
    /\ believes' = [believes EXCEPT ![w] = FALSE]
    /\ executing' = [executing EXCEPT ![w] = FALSE]
    /\ UNCHANGED <<jobState, jobOwner, leaseValid, attempts, wrote, stalled, alive, pendingClaim, writer>>

(***************************************************************************)
(* Next: Todas las acciones posibles.                                      *)
(***************************************************************************)
Next ==
    \/ \E w \in Workers:
        \/ ClaimAtomic(w)
        \/ ClaimRead(w)
        \/ ClaimWrite(w)
        \/ Renew(w)
        \/ RenewFails(w)
        \/ StartExecuting(w)
        \/ BlindWrite(w)
        \/ FinishFailed(w)
        \/ Stall(w)
        \/ LeaseExpires(w)
        \/ Crash(w)
        \/ Recovery(w)
        \/ Abort(w)
    \/ MaxAttemptsExceeded

Spec == Init /\ [][Next]_vars /\ WF_vars(Next)

(***************************************************************************)
(* INVARIANTES CON SENTIDO                                                  *)
(***************************************************************************)

(* NoZombieWrite: El writer era el holder vigente al momento de escribir.  *)
(* El invariante real: si alguien escribió, ese worker ERA el owner.       *)
(* El bug H1 permite que w1 escriba aunque jobOwner ya sea w2.             *)
(* EXPECT-VIOLATION con BugNoFence=TRUE                                    *)
NoZombieWrite ==
    writer # NULL => (jobOwner = writer)

(* AtMostOneWrite: El resultado se escribe a lo sumo una vez.              *)
(* Solo un worker tiene wrote=TRUE.                                        *)
(* EXPECT-VIOLATION con BugNoCAS=TRUE                                      *)
AtMostOneWrite ==
    Cardinality({w \in Workers: wrote[w]}) <= 1

(* DoneIsTerminal: Un job 'done' no vuelve a correr.                       *)
DoneIsTerminal ==
    jobState = "done" => ~(\E w \in Workers: executing[w])

(* El job eventualmente termina o falla *)
Liveness ==
    <>(jobState \in {"done", "failed"})

=============================================================================
