-------------------------------- MODULE FedLedger --------------------------------
(* TLA+ spec for the federated ledger between two nubecitas (W7).

Simplified model:
- Track seq numbers only (not full entries)
- Verify seq is monotonic

Invariants:
- NoEntryWithoutBothSigs: (not modeled here, see code)
- ChainIntegrity: seq is monotonic
- NoDoubleCharge: same seq cannot appear twice
*)

EXTENDS Naturals, Sequences, FiniteSets

CONSTANTS 
    MaxSeq,           \* Maximum sequence number
    BugNoSeqCheck     \* TRUE to disable seq check (buggy version)

VARIABLES
    seqs,             \* Set of seq numbers recorded
    nextSeq           \* Next expected seq number

vars == <<seqs, nextSeq>>

TypeOK ==
    /\ seqs \subseteq (1..MaxSeq)
    /\ nextSeq \in Nat

Init ==
    /\ seqs = {}
    /\ nextSeq = 1

(* Provider sends a usage report with seq *)
SendReport(seq) ==
    /\ seq <= MaxSeq
    /\ IF BugNoSeqCheck
       THEN TRUE  \* Buggy: no check
       ELSE seq = nextSeq
    /\ seqs' = seqs \union {seq}
    /\ nextSeq' = IF BugNoSeqCheck THEN nextSeq ELSE nextSeq + 1

Terminating ==
    /\ nextSeq > MaxSeq
    /\ UNCHANGED vars

Next ==
    \/ \E seq \in 1..MaxSeq: SendReport(seq)
    \/ Terminating

Spec == Init /\ [][Next]_vars

-----------------------------------------------------------------------------
(* Invariants *)

(* Chain integrity: seq numbers are contiguous from 1 to nextSeq-1 *)
(* When BugNoSeqCheck=TRUE, seqs can be arbitrary, breaking this *)
ChainIntegrity ==
    Cardinality(seqs) = nextSeq - 1

(* All recorded seqs should be less than nextSeq *)
(* When BugNoSeqCheck=TRUE, nextSeq doesn't advance, so this fails *)
NoDoubleSeq ==
    \A s \in seqs: s < nextSeq

=============================================================================
