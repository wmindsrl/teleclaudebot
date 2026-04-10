---
name: todo
description: Raccolta requisiti interattiva per nuove feature — una domanda alla volta, poi genera task strutturati in TODO.md
---

L'utente vuole aggiungere nuovi task a TODO.md. Il tuo compito e capire
esattamente cosa serve prima di scrivere qualsiasi cosa.

**IMPORTANTE**: Leggi CLAUDE.md per capire il contesto del progetto (stack,
convenzioni, struttura). Usa questa conoscenza per fare domande mirate.

## Input

L'utente ha scritto: $ARGUMENTS

Se vuoto, chiedi "Cosa vuoi aggiungere?".

## Fase 1 — Intervista (una domanda alla volta)

Fai domande per chiarire questi aspetti. UNA domanda per messaggio, mai piu di una.
Salta le domande a cui l'utente ha gia risposto nell'input iniziale.

1. **Obiettivo** — Cosa deve fare? Che problema risolve? Per chi?
2. **Comportamento** — Come funziona nel dettaglio? Cosa succede quando...?
   Esplora i casi limite: errori, stati vuoti, utente non autenticato, offline.
3. **Architettura** — Tocca DB (nuove tabelle/colonne)? API? Nuovi componenti?
   Modifica flussi esistenti?
4. **Scope** — Cosa e dentro e cosa e fuori? Ci sono dipendenze con task esistenti?
5. **Priorita** — Quanto e urgente? (high/medium/low)

Regole per le domande:
- Sii specifico al contesto del progetto (leggi CLAUDE.md), non generico.
- Se qualcosa e ovvio dal contesto, non chiederlo.
- Proponi opzioni concrete quando possibile: "Preferisci A o B?" e meglio di "Come vorresti fare?".
- Quando hai abbastanza informazioni per scrivere task azionabili, fermati.

## Fase 2 — Proposta task

Quando hai capito tutto:

1. Mostra un riepilogo di quello che hai capito (3-5 righe max).
2. Elenca i task proposti nel formato:
   ```
   - [ ] Descrizione concreta e azionabile | ruolo | priorita
   ```
3. Raggruppa sotto la sezione TODO.md appropriata (esistente o nuova).
4. Chiedi conferma: "Aggiungo questi task a TODO.md?"

Regole per i task:
- Ogni task deve essere completabile da un singolo agente in una sessione.
- Se un task e troppo grande, spezzalo.
- Ordine logico: DB/migration prima, poi backend, poi frontend.
- Includi dettagli tecnici rilevanti (nomi tabelle, file da modificare, pattern da seguire).
- Ruoli possibili: `dev`, `ux`, `data`.

## Fase 3 — Scrittura

Dopo conferma, leggi TODO.md e aggiungi i task nella sezione corretta.
Se la sezione non esiste, creala con `## Nome Sezione` prima del separatore `---`.
