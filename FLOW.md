# Personal Service WhatsApp Bot — Full Flow

## One diagram, start to finish

```mermaid
flowchart TD
    subgraph PHONE["User's phone"]
        A1[Sends text to +919319700416]
        A2[Receives reply]
    end

    subgraph YC["YCloud / api.ycloud.com"]
        Y1[Inbound webhook]
        Y2["POST /v2/whatsapp/messages<br/>X-API-Key header"]
    end

    subgraph TUNNEL["ngrok tunnel"]
        N1["https://xxx.ngrok-free.app/webhook<br/>-> localhost:5000"]
    end

    subgraph APP["app.py - Flask server on :5000"]
        direction TB
        W1["POST /webhook<br/>receive_webhook"]
        W2["_inbound_messages<br/>extract message"]
        W3["_extract_text<br/>pull out body"]
        W4{"duplicate<br/>message id?"}
        W5{"which command?"}

        C1["/reset /clear<br/>wipe history"]
        C2["/help /start<br/>send help text"]
        C3["/about /services<br/>/pricing /book /contact<br/>(static text from<br/>info.py CONTENT, no LLM)"]
        C4["/lead business | want | budget<br/>persist to SQLite leads table"]
        C5["/leads<br/>list recent leads"]
        C6["/remind time note<br/>store reminder"]
        C7["/sync<br/>force Google Sheets push"]
        C8["anything else<br/>-> Router LLM"]
        R1["_respond thread<br/>runs off-thread"]
        R2["send reply<br/>YCloudClient"]
    end

    subgraph ROUTER["Stage 1 - Router LLM<br/>(slim persona, no detail blocks)"]
        L1["LLMClient.reply<br/>ROUTER_SYSTEM_PROMPT + history"]
        L2{"reply contains<br/>a DETAIL tag?"}
        KW["keyword fallback<br/>info.detect_topics(text)<br/>if router did NOT tag"]
    end

    subgraph DETAIL["Stage 2 - Detail LLM<br/>(only if router emitted a tag)"]
        D1["info.detail_prompt_for<br/>fetch matching CONTENT block(s)"]
        D2["LLMClient.reply<br/>persona + facts + question"]
    end

    subgraph CONTENT["bot/profiles/info.py<br/>single source of truth"]
        CT["CONTENT dict<br/>about / services / pricing<br/>booking / contact"]
    end

    subgraph LLM["bot/llm.py - LLMClient"]
        L3["OmniRoute<br/>127.0.0.1:20128<br/>model: my"]
    end

    subgraph MEM["bot/memory.py - in RAM, dies on restart"]
        M1["ConversationStore<br/>last 20 msgs per chat"]
        M2["SeenMessages<br/>dedup by id, 10 min"]
    end

    subgraph STORE["bot/store.py - SQLite data/bot.db"]
        S1["conversations table<br/>every LLM exchange"]
        S2["leads table<br/>business, want, budget,<br/>urgency, notes, synced"]
        S3["reminders table<br/>due_at, status"]
        RL["reminder_loop thread<br/>fires due reminders<br/>within 24h window"]
    end

    subgraph SHEETS["Google Sheets sync<br/>bot/sheets.py"]
        G1["background sync thread<br/>every SHEETS_SYNC_INTERVAL sec"]
        G2["Leads tab<br/>appended to spreadsheet"]
        G3["Conversations tab<br/>appended to spreadsheet"]
    end

    A1 --> Y1
    Y1 --> N1
    N1 --> W1
    W1 --> W2
    W2 --> W3
    W3 --> W4
    W4 -->|yes: already seen| Z1[skip - return 200]
    W4 -->|no: new| W5

    W5 -->|reset or clear| C1
    W5 -->|help or start| C2
    W5 -->|about/services/pricing<br/>book/contact| C3
    W5 -->|lead| C4
    W5 -->|leads| C5
    W5 -->|remind| C6
    W5 -->|sync| C7
    W5 -->|other text| C8

    C1 --> R2
    C2 --> R2
    C3 --> R2
    C4 --> S2
    C4 --> R2
    C5 --> S2
    C5 --> R2
    C6 --> S3
    C6 --> R2
    C7 --> G1
    C7 --> R2
    C8 --> R1

    R1 --> L1
    L1 --> L3
    L3 -->|answer| L2
    L2 -->|no tag - normal reply| R2
    L2 -->|"tag e.g. DETAIL:pricing"| D1
    D1 --> CT
    CT --> D2
    D2 --> L3
    L3 -->|detail answer| R2

    R1 --> S1
    S1 --> M1
    P1[MyServiceProfile<br/>ROUTER_SYSTEM_PROMPT] -. prompt .-> L1
    M1 -. history .-> L1
    L1 -. saves turn .-> M1
    W4 -. reads and writes .-> M2

    R2 --> Y2
    Y2 --> A2

    L3 -. if down .-> F1[fallback text<br/>sent instead]
    F1 --> R2

    RL -->|fires due reminders| Y2
    S3 -->|pending rows| RL

    G1 -->|unsynced leads| S2
    G1 -->|unsynced convos| S1
    G1 -->|append rows| G2
    G1 -->|append rows| G3
    G2 --> GS[Founder opens on phone<br/>no DB access needed]
    G3 --> GS

    classDef phone fill:#e1f5ff,stroke:#01579b,color:#000
    classDef cloud fill:#fff3e0,stroke:#e65100,color:#000
    classDef app fill:#e8f5e9,stroke:#1b5e20,color:#000
    classDef router fill:#f3e5f5,stroke:#4527a0,color:#000
    classDef detail fill:#ede7f6,stroke:#5e35b1,color:#000
    classDef content fill:#fff9c4,stroke:#f57f17,color:#000
    classDef llm fill:#f3e5f5,stroke:#4527a0,color:#000
    classDef mem fill:#fff9c4,stroke:#f57f17,color:#000
    classDef store fill:#ede7f6,stroke:#5e35b1,color:#000
    classDef gsheet fill:#fce4ec,stroke:#880e4f,color:#000
    classDef fail fill:#ffebee,stroke:#b71c1c,color:#000

    class A1,A2 phone
    class Y1,Y2 cloud
    class W1,W2,W3,W4,W5,C1,C2,C3,C4,C5,C6,C7,C8,R1,R2,N1 app
    class L1,L2,L3 router
    class D1,D2 detail
    class CT,P1 content
    class M1,M2 mem
    class S1,S2,S3,RL store
    class G1,G2,G3,GS gsheet
    class F1,Z1 fail
```

## Where each business detail lives

All About / Services / Pricing / Booking / Contact text lives in **one file** —
`bot/profiles/info.py` — the `CONTENT` dict. Everything else reads from it:

| Detail | Where it lives | Used by |
|---|---|---|
| Who we are (About) | `CONTENT["about"]` | `/about` command + detail LLM call |
| What we build (Services) | `CONTENT["services"]` | `/services` command + detail LLM call |
| Cost (Pricing) | `CONTENT["pricing"]` | `/pricing` command + detail LLM call |
| Next step (Booking) | `CONTENT["booking"]` | `/book` command + detail LLM call |
| How to reach us (Contact) | `CONTENT["contact"]` | `/contact` command + detail LLM call |

The **router persona** (tone, boundaries, routing rules) lives in
`info.ROUTER_SYSTEM_PROMPT`. The main LLM only sees that slim prompt; the
specific About/Services/Pricing/Booking/Contact block is injected into a
second, focused LLM call only when the router emits a `DETAIL:topic` tag.

```
bot/profiles/info.py
├── CONTENT            ← the 5 detail blocks (edit text here, one place)
├── ROUTER_SYSTEM_PROMPT  ← slim stage-1 persona (tone/boundaries/routing)
├── DETAIL_TOPICS      ← ("about","services","pricing","booking","contact")
├── DETAIL_RULES       ← "answer from facts only" instruction
└── detail_prompt_for(topics, msg) → (system_prompt, user_msg) for stage 2
```

## The two-stage router → detail flow

1. **Every non-command message** goes to the **Router LLM** with only
   `ROUTER_SYSTEM_PROMPT` (no detail blocks, so it stays fast and cheap).
2. The router either:
   - answers normally (greeting / small talk / lead detail), **or**
   - replies with a tag like `[DETAIL:pricing]` when the topic needs facts.
3. `app.py` detects the tag with a regex, calls
   `info.detail_prompt_for(topics, question)` which pulls **only the matching
   `CONTENT` block(s)**, then makes a second LLM call with those facts injected.
4. **Keyword fallback**: if the router did *not* tag but the customer's message
   contains pricing / services / about / booking / contact cues,
   `info.detect_topics(text)` (regex keyword match) triggers the same detail
   stage — so a grounded answer still happens even when the model forgets to tag.
5. The second answer is what the customer sees — grounded in exactly the
   relevant detail, not the whole prompt.

## The "no-cost" exits (no LLM call)

| Command | What happens | Where |
|---|---|---|
| `/reset`, `/clear` | Wipes `ConversationStore`, replies `cleared_text` | `app.py` |
| `/help`, `/start` | Replies `help_text` (profile string) | `app.py` |
| `/about`, `/services`, `/pricing`, `/book`, `/contact` | Static text from `CONTENT` | `app.py` → `info.py` |
| `/lead` | Parses fields, `store.save_lead()`, confirms | `app.py` → SQLite |
| `/leads` | `store.list_leads()`, renders list | `app.py` → SQLite |
| `/remind` | `store.add_reminder()`, worker fires within 24h | `app.py` → SQLite |
| `/sync` | `bot.sheets.sync_leads()` + `sync_conversations()` | `app.py` → Google Sheets |

Everything else goes through the Router LLM (OmniRoute → model `my`), and the
exchange is persisted to the `conversations` table + in-RAM `ConversationStore`.

## What dies on restart

| State | Location | Survives restart? |
|---|---|---|
| `ConversationStore` (last 20 msgs) | RAM | ❌ No |
| `SeenMessages` (dedup window) | RAM | ❌ No |
| `conversations` table | `data/bot.db` | ✅ Yes |
| `leads` table | `data/bot.db` | ✅ Yes |
| `reminders` table (pending) | `data/bot.db` | ✅ Yes — worker re-fires on boot |
| Synced flag | `data/bot.db` | ✅ Yes — rows queued across restarts |
| Google Sheets content | Cloud | ✅ Yes — append-only |
| `CONTENT` / router prompt | `bot/profiles/info.py` | ✅ Yes — code, versioned |

## Google Sheets sync

- **Background thread** polls every `SHEETS_SYNC_INTERVAL` seconds (default 60).
- **`/sync`** forces an immediate push.
- **Idempotent**: the `synced` flag prevents double-inserts across restarts.
- **Setup**: GCP service account → JSON key → share sheet as editor (see `.env.example`).

## YCloud webhook signature

`REQUIRE_SIGNATURE` is currently a no-op placeholder. When YCloud's signature
scheme is confirmed in the console, implement it in `receive_webhook()` before
the `payload` is accepted. Until then, the warning in the log is expected.


    subgraph ROUTER["Stage 1 - Router LLM<br/>(slim persona, no detail blocks)"]
        L1["LLMClient.reply<br/>ROUTER_SYSTEM_PROMPT + history"]
        L2{"reply contains<br/>[DETAIL:*] tag?"}
    end

    subgraph DETAIL["Stage 2 - Detail LLM<br/>(only if router emitted a tag)"]
        D1["info.detail_prompt_for<br/>fetch matching CONTENT block(s)"]
        D2["LLMClient.reply<br/>persona + facts + question"]
    end

    subgraph CONTENT["bot/profiles/info.py<br/>single source of truth"]
        CT["CONTENT dict<br/>about / services / pricing<br/>booking / contact"]
    end

    subgraph LLM["bot/llm.py - LLMClient"]
        L3["OmniRoute<br/>127.0.0.1:20128<br/>model: my"]
    end

    subgraph MEM["bot/memory.py - in RAM, dies on restart"]
        M1["ConversationStore<br/>last 20 msgs per chat"]
        M2["SeenMessages<br/>dedup by id, 10 min"]
    end

    subgraph STORE["bot/store.py - SQLite data/bot.db"]
        S1["conversations table<br/>every LLM exchange"]
        S2["leads table<br/>business, want, budget,<br/>urgency, notes, synced"]
        S3["reminders table<br/>due_at, status"]
        RL["reminder_loop thread<br/>fires due reminders<br/>within 24h window"]
    end

    subgraph SHEETS["Google Sheets sync<br/>bot/sheets.py"]
        G1["background sync thread<br/>every SHEETS_SYNC_INTERVAL sec"]
        G2["Leads tab<br/>appended to spreadsheet"]
        G3["Conversations tab<br/>appended to spreadsheet"]
    end

    A1 --> Y1
    Y1 --> N1
    N1 --> W1
    W1 --> W2
    W2 --> W3
    W3 --> W4
    W4 -->|yes: already seen| Z1[skip - return 200]
    W4 -->|no: new| W5

    W5 -->|reset or clear| C1
    W5 -->|help or start| C2
    W5 -->|about/services/pricing<br/>book/contact| C3
    W5 -->|lead| C4
    W5 -->|leads| C5
    W5 -->|remind| C6
    W5 -->|sync| C7
    W5 -->|other text| C8

    C1 --> R2
    C2 --> R2
    C3 --> R2
    C4 --> S2
    C4 --> R2
    C5 --> S2
    C5 --> R2
    C6 --> S3
    C6 --> R2
    C7 --> G1
    C7 --> R2
    C8 --> R1

    R1 --> L1
    L1 --> L3
    L3 -->|answer| L2
    L2 -->|no tag - normal reply| R2
    L2 -->|"tag e.g. DETAIL:pricing"| D1
    D1 --> CT
    CT --> D2
    D2 --> L3
    L3 -->|detail answer| R2

    R1 --> S1
    S1 --> M1
    P1[MyServiceProfile<br/>ROUTER_SYSTEM_PROMPT] -. prompt .-> L1
    M1 -. history .-> L1
    L1 -. saves turn .-> M1
    W4 -. reads and writes .-> M2

    R2 --> Y2
    Y2 --> A2

    L3 -. if down .-> F1[fallback text<br/>sent instead]
    F1 --> R2

    RL -->|fires due reminders| Y2
    S3 -->|pending rows| RL

    G1 -->|unsynced leads| S2
    G1 -->|unsynced convos| S1
    G1 -->|append rows| G2
    G1 -->|append rows| G3
    G2 --> GS[Founder opens on phone<br/>no DB access needed]
    G3 --> GS

    classDef phone fill:#e1f5ff,stroke:#01579b,color:#000
    classDef cloud fill:#fff3e0,stroke:#e65100,color:#000
    classDef app fill:#e8f5e9,stroke:#1b5e20,color:#000
    classDef router fill:#f3e5f5,stroke:#4527a0,color:#000
    classDef detail fill:#ede7f6,stroke:#5e35b1,color:#000
    classDef content fill:#fff9c4,stroke:#f57f17,color:#000
    classDef llm fill:#f3e5f5,stroke:#4527a0,color:#000
    classDef mem fill:#fff9c4,stroke:#f57f17,color:#000
    classDef store fill:#ede7f6,stroke:#5e35b1,color:#000
    classDef gsheet fill:#fce4ec,stroke:#880e4f,color:#000
    classDef fail fill:#ffebee,stroke:#b71c1c,color:#000

    class A1,A2 phone
    class Y1,Y2 cloud
    class W1,W2,W3,W4,W5,C1,C2,C3,C4,C5,C6,C7,C8,R1,R2,N1 app
    class L1,L2,L3 router
    class D1,D2 detail
    class CT,P1 content
    class M1,M2 mem
    class S1,S2,S3,RL store
    class G1,G2,G3,GS gsheet
    class F1,Z1 fail
```

## Where each business detail lives

All About / Services / Pricing / Booking / Contact text lives in **one file** —
`bot/profiles/info.py` — the `CONTENT` dict. Everything else reads from it:

| Detail | Where it lives | Used by |
|---|---|---|
| Who we are (About) | `CONTENT["about"]` | `/about` command + detail LLM call |
| What we build (Services) | `CONTENT["services"]` | `/services` command + detail LLM call |
| Cost (Pricing) | `CONTENT["pricing"]` | `/pricing` command + detail LLM call |
| Next step (Booking) | `CONTENT["booking"]` | `/book` command + detail LLM call |
| How to reach us (Contact) | `CONTENT["contact"]` | `/contact` command + detail LLM call |

The **router persona** (tone, boundaries, routing rules) lives in
`info.ROUTER_SYSTEM_PROMPT`. The main LLM only sees that slim prompt; the
specific About/Services/Pricing/Booking/Contact block is injected into a
second, focused LLM call only when the router emits a `[DETAIL:topic]` tag.

```
bot/profiles/info.py
├── CONTENT            ← the 5 detail blocks (edit text here, one place)
├── ROUTER_SYSTEM_PROMPT  ← slim stage-1 persona (tone/boundaries/routing)
├── DETAIL_TOPICS      ← ("about","services","pricing","booking","contact")
├── DETAIL_RULES       ← "answer from facts only" instruction
└── detail_prompt_for(topics, msg) → (system_prompt, user_msg) for stage 2
```

## The two-stage router → detail flow

1. **Every non-command message** goes to the **Router LLM** with only
   `ROUTER_SYSTEM_PROMPT` (no detail blocks, so it stays fast and cheap).
2. The router either:
   - answers normally (greeting / small talk / lead detail), **or**
   - replies with a tag like `[DETAIL:pricing]` when the topic needs facts.
3. `app.py` detects the tag with a regex, calls
   `info.detail_prompt_for(topics, question)` which pulls **only the matching
   `CONTENT` block(s)**, then makes a second LLM call with those facts injected.
4. The second answer is what the customer sees — grounded in exactly the
   relevant detail, not the whole prompt.

## The "no-cost" exits (no LLM call)

| Command | What happens | Where |
|---|---|---|
| `/reset`, `/clear` | Wipes `ConversationStore`, replies `cleared_text` | `app.py` |
| `/help`, `/start` | Replies `help_text` (profile string) | `app.py` |
| `/about`, `/services`, `/pricing`, `/book`, `/contact` | Static text from `CONTENT` | `app.py` → `info.py` |
| `/lead <business> \| <want> \| <budget>` | Parses fields, `store.save_lead()`, confirms | `app.py` → SQLite |
| `/leads` | `store.list_leads()`, renders list | `app.py` → SQLite |
| `/remind <time> [note]` | `store.add_reminder()`, worker fires within 24h | `app.py` → SQLite |
| `/sync` | `bot.sheets.sync_leads()` + `sync_conversations()` | `app.py` → Google Sheets |

Everything else goes through the Router LLM (OmniRoute → model `my`), and the
exchange is persisted to the `conversations` table + in-RAM `ConversationStore`.

## What dies on restart

| State | Location | Survives restart? |
|---|---|---|
| `ConversationStore` (last 20 msgs) | RAM | ❌ No |
| `SeenMessages` (dedup window) | RAM | ❌ No |
| `conversations` table | `data/bot.db` | ✅ Yes |
| `leads` table | `data/bot.db` | ✅ Yes |
| `reminders` table (pending) | `data/bot.db` | ✅ Yes — worker re-fires on boot |
| Synced flag (`synced = 0/1`) | `data/bot.db` | ✅ Yes — rows queued across restarts |
| Google Sheets content | Cloud | ✅ Yes — append-only |
| `CONTENT` / router prompt | `bot/profiles/info.py` | ✅ Yes — code, versioned |

## Google Sheets sync

- **Background thread** polls every `SHEETS_SYNC_INTERVAL` seconds (default 60).
- **`/sync`** forces an immediate push.
- **Idempotent**: the `synced` flag prevents double-inserts across restarts.
- **Setup**: GCP service account → JSON key → share sheet as editor (see `.env.example`).

## YCloud webhook signature

`REQUIRE_SIGNATURE` is currently a no-op placeholder. When YCloud's signature
scheme is confirmed in the console, implement it in `receive_webhook()` before
the `payload` is accepted. Until then, the warning in the log is expected.
        C2["/help /start<br/>send help text"]
        C3["/about /services<br/>/pricing /book /contact<br/>(static text from CONTENT,<br/>NO LLM)"]
        C4["/lead business | want | budget<br/>persist to SQLite leads table"]
        C5["/leads<br/>list recent leads"]
        C6["/remind <time> [note]<br/>store reminder"]
        C7["/sync<br/>force Google Sheets push"]
        C8["anything else<br/>-> Router LLM"]
        R1["_respond thread<br/>runs off-thread"]
        R2["send reply<br/>YCloudClient"]
    end

    subgraph ROUTER["Stage 1 - Router LLM<br/>(slim persona, no detail blocks)"]
        RL1["LLMClient.reply<br/>ROUTER_SYSTEM_PROMPT + history"]
        RL2{"reply has<br/>[DETAIL:*] tag?"}
    end

    subgraph DETAIL["Stage 2 - Detail LLM<br/>(only when router emits a tag)"]
        DL1["profile_info.detail_prompt_for<br/>fetches matching CONTENT block"]
        DL2["LLMClient.reply<br/>persona + facts + question"]
    end

    subgraph CONTENT["bot/profiles/info.py<br/>single source of truth"]
        CT1["CONTENT dict<br/>about / services / pricing<br/>/ booking / contact"]
        CT2["ROUTER_SYSTEM_PROMPT"]
    end

    subgraph LLM["bot/llm.py - LLMClient"]
        L3["OmniRoute<br/>127.0.0.1:20128<br/>model: my"]
    end

    subgraph MEM["bot/memory.py - in RAM, dies on restart"]
        M1["ConversationStore<br/>last 20 msgs per chat"]
        M2["SeenMessages<br/>dedup by id, 10 min"]
    end

    subgraph STORE["bot/store.py - SQLite data/bot.db"]
        S1["conversations table<br/>every LLM exchange"]
        S2["leads table<br/>business, want, budget,<br/>urgency, notes, synced"]
        S3["reminders table<br/>due_at, status"]
        RL["reminder_loop thread<br/>fires due reminders<br/>within 24h window"]
    end

    subgraph SHEETS["Google Sheets sync<br/>bot/sheets.py"]
        G1["background sync thread<br/>every SHEETS_SYNC_INTERVAL sec"]
        G2["Leads tab<br/>appended to spreadsheet"]
        G3["Conversations tab<br/>appended to spreadsheet"]
    end

    A1 --> Y1
    Y1 --> N1
    N1 --> W1
    W1 --> W2
    W2 --> W3
    W3 --> W4
    W4 -->|yes: already seen| Z1[skip - return 200]
    W4 -->|no: new| W5

    W5 -->|reset or clear| C1
    W5 -->|help or start| C2
    W5 -->|about/services/pricing<br/>book/contact| C3
    W5 -->|lead| C4
    W5 -->|leads| C5
    W5 -->|remind| C6
    W5 -->|sync| C7
    W5 -->|other text| C8

    C1 --> R2
    C2 --> R2
    C3 --> R2
    C4 --> S2
    C4 --> R2
    C5 --> S2
    C5 --> R2
    C6 --> S3
    C6 --> R2
    C7 --> G1
    C7 --> R2
    C8 --> R1

    R1 --> RL1
    RL1 --> RL2

    RL2 -->|no tag<br/>(greeting, small talk,<br/>lead detail)| R2
    RL2 -->|tag e.g.<br/>[DETAIL:pricing]| DL1
    DL1 --> DL2
    DL2 --> R2

    CT2 -.provides.-> RL1
    CT1 -.provides.-> DL1
    RL1 --> L3
    DL2 --> L3
    L3 -. if down .-> F1[fallback text<br/>sent instead]
    F1 --> R2

    R1 --> S1
    S1 --> M1
    M1 -. history .-> RL1
    W4 -. reads and writes .-> M2
    R1 -. saves turn .-> M1

    R2 --> Y2
    Y2 --> A2

    RL -->|fires due reminders| Y2
    S3 -->|pending rows| RL

    G1 -->|unsynced leads| S2
    G1 -->|unsynced convos| S1
    G1 -->|append rows| G2
    G1 -->|append rows| G3
    G2 --> GS[Founder opens on phone<br/>no DB access needed]
    G3 --> GS

    classDef phone fill:#e1f5ff,stroke:#01579b,color:#000
    classDef cloud fill:#fff3e0,stroke:#e65100,color:#000
    classDef app fill:#e8f5e9,stroke:#1b5e20,color:#000
    classDef router fill:#fff9c4,stroke:#f57f17,color:#000
    classDef detail fill:#f3e5f5,stroke:#4527a0,color:#000
    classDef content fill:#ede7f6,stroke:#5e35b1,color:#000
    classDef llm fill:#f3e5f5,stroke:#4527a0,color:#000
    classDef mem fill:#fff9c4,stroke:#f57f17,color:#000
    classDef store fill:#ede7f6,stroke:#5e35b1,color:#000
    classDef gsheet fill:#fce4ec,stroke:#880e4f,color:#000
    classDef fail fill:#ffebee,stroke:#b71c1c,color:#000

    class A1,A2 phone
    class Y1,Y2 cloud
    class W1,W2,W3,W4,W5,C1,C2,C3,C4,C5,C6,C7,C8,R1,R2,N1 app
    class RL1,RL2 router
    class DL1,DL2 detail
    class CT1,CT2 content
    class L3 llm
    class M1,M2 mem
    class S1,S2,S3,RL store
    class G1,G2,G3,GS gsheet
    class F1,Z1 fail
```

## Where each piece of business content lives

All About / Services / Pricing / Booking / Contact text lives in **one file**:

```
bot/profiles/info.py
├── CONTENT dict        ← the 5 blocks (edit text here)
├── ROUTER_SYSTEM_PROMPT ← the slim stage-1 persona
├── DETAIL_RULES        ← the "answer from facts only" instruction
├── DETAIL_TOPICS       ← ("about","services","pricing","booking","contact")
└── detail_prompt_for()  ← builds the stage-2 prompt for a given topic
```

| What | Edit here | Also used by |
|---|---|---|
| About text | `CONTENT["about"]` | `/about` command + detail LLM call |
| Services text | `CONTENT["services"]` | `/services` command + detail LLM call |
| Pricing tiers | `CONTENT["pricing"]` | `/pricing` command + detail LLM call |
| Booking flow | `CONTENT["booking"]` | `/book` command + detail LLM call |
| Contact info | `CONTENT["contact"]` | `/contact` command + detail LLM call |
| Persona / tone / boundaries | `ROUTER_SYSTEM_PROMPT` | every router call |

Edit `info.py` once, and the slash commands and the LLM detail answers stay in sync automatically.

## The two-stage router → detail flow

| Stage | When | What the LLM sees |
|---|---|---|
| **1 — Router** | Every non-command message | `ROUTER_SYSTEM_PROMPT` + history (slim, no detail blocks) |
| **2 — Detail** | Only when router emits a `[DETAIL:*]` tag | persona + `DETAIL_RULES` + the matching `CONTENT` block(s) + the customer's question |

- **Normal messages** (greetings, small talk, lead details): router answers directly → sent to user.
- **Topic messages** (about/services/pricing/booking/contact): router replies `[DETAIL:topic]` → Python strips the tag, runs stage 2 with the facts → user sees the grounded answer.
- **Slash commands** (`/about` `/services` `/pricing` `/book` `/contact`): answered instantly from `CONTENT`, no LLM call at all.

## The "no-cost" exits (no LLM call)

| Command | What happens | Where |
|---|---|---|
| `/reset`, `/clear` | Wipes `ConversationStore`, replies `cleared_text` | `app.py` |
| `/help`, `/start` | Replies `help_text` (profile string) | `app.py` |
| `/about`, `/services`, `/pricing`, `/book`, `/contact` | Reads from `CONTENT` dict, instant reply | `app.py` → `info.py` |
| `/lead <business> \| <want> \| <budget>` | Parses fields, `store.save_lead()`, confirms | `app.py` → SQLite |
| `/leads` | `store.list_leads()`, renders list | `app.py` → SQLite |
| `/remind <time> [note]` | `store.add_reminder()`, worker fires within 24h | `app.py` → SQLite |
| `/sync` | `bot.sheets.sync_leads()` + `sync_conversations()` | `app.py` → Google Sheets |

## What dies on restart

| State | Location | Survives restart? |
|---|---|---|
| `ConversationStore` (last 20 msgs) | RAM | ❌ No |
| `SeenMessages` (dedup window) | RAM | ❌ No |
| `conversations` table | `data/bot.db` | ✅ Yes |
| `leads` table | `data/bot.db` | ✅ Yes |
| `reminders` table (pending) | `data/bot.db` | ✅ Yes — worker re-fires on boot |
| Synced flag (`synced = 0/1`) | `data/bot.db` | ✅ Yes — rows queued across restarts |
| Google Sheets content | Cloud | ✅ Yes — append-only |
| `CONTENT` blocks | `bot/profiles/info.py` | ✅ Yes — code, versioned |

## Google Sheets sync

- **Background thread** polls every `SHEETS_SYNC_INTERVAL` seconds (default 60).
- **`/sync`** forces an immediate push.
- **Idempotent**: the `synced` flag prevents double-inserts across restarts.
- **Setup**: GCP service account → JSON key → share sheet as editor (see `.env.example`).

## YCloud webhook signature

`REQUIRE_SIGNATURE` is currently a no-op placeholder. When YCloud's signature scheme is confirmed in the console, implement it in `receive_webhook()` before the `payload` is accepted. Until then, the warning in the log is expected.
        L3["OmniRoute<br/>127.0.0.1:20128<br/>model: my"]
    end

    subgraph MEM["bot/memory.py - in RAM, dies on restart"]
        M1["ConversationStore<br/>last 20 msgs per chat"]
        M2["SeenMessages<br/>dedup by id, 10 min"]
    end

    subgraph STORE["bot/store.py - SQLite data/bot.db"]
        S1["conversations table<br/>every LLM exchange"]
        S2["leads table<br/>business, want, budget,<br/>urgency, notes, synced"]
        S3["reminders table<br/>due_at, status"]
        RL["reminder_loop thread<br/>fires due reminders<br/>within 24h window"]
    end

    subgraph SHEETS["Google Sheets sync<br/>bot/sheets.py"]
        G1["background sync thread<br/>every SHEETS_SYNC_INTERVAL sec"]
        G2["Leads tab<br/>appended to spreadsheet"]
        G3["Conversations tab<br/>appended to spreadsheet"]
    end

    A1 --> Y1
    Y1 --> N1
    N1 --> W1
    W1 --> W2
    W2 --> W3
    W3 --> W4
    W4 -->|yes: already seen| Z1[skip - return 200]
    W4 -->|no: new| W5

    W5 -->|reset or clear| C1
    W5 -->|help or start| C2
    W5 -->|services/pricing/book| C3
    W5 -->|lead| C4
    W5 -->|leads| C5
    W5 -->|remind| C6
    W5 -->|sync| C7
    W5 -->|other text| C8

    C1 --> R2
    C2 --> R2
    C3 --> R2
    C4 --> S2
    C4 --> R2
    C5 --> S2
    C5 --> R2
    C6 --> S3
    C6 --> R2
    C7 --> G1
    C7 --> R2
    C8 --> R1

    R1 --> L1
    L1 --> L3
    L3 -->|model answer| R2
    R1 --> S1
    S1 --> M1

    P1[MyServiceProfile<br/>system_prompt + static commands] -. prompt .-> L1
    P1 -. command text .-> C3

    M1 -. history .-> L1
    W4 -. reads and writes .-> M2
    L1 -. saves turn .-> M1

    R2 --> Y2
    Y2 --> A2

    L3 -. if down .-> F1[fallback text<br/>sent instead]
    F1 --> R2

    RL -->|fires due reminders| Y2
    S3 -->|pending rows| RL

    G1 -->|unsynced leads| S2
    G1 -->|unsynced convos| S1
    G1 -->|append rows| G2
    G1 -->|append rows| G3
    G2 --> GS[Founder opens on phone<br/>no DB access needed]
    G3 --> GS

    classDef phone fill:#e1f5ff,stroke:#01579b,color:#000
    classDef cloud fill:#fff3e0,stroke:#e65100,color:#000
    classDef app fill:#e8f5e9,stroke:#1b5e20,color:#000
    classDef llm fill:#f3e5f5,stroke:#4527a0,color:#000
    classDef mem fill:#fff9c4,stroke:#f57f17,color:#000
    classDef store fill:#ede7f6,stroke:#5e35b1,color:#000
    classDef gsheet fill:#fce4ec,stroke:#880e4f,color:#000
    classDef fail fill:#ffebee,stroke:#b71c1c,color:#000

    class A1,A2 phone
    class Y1,Y2 cloud
    class W1,W2,W3,W4,W5,C1,C2,C3,C4,C5,C6,C7,C8,R1,R2,N1 app
    class L1,L3 llm
    class M1,M2 mem
    class S1,S2,S3,RL,P1 store
    class G1,G2,G3,GS gsheet
    class F1,Z1 fail
```

## Legend

| Color | Layer |
|---|---|
| 🔵 Blue | User's phone |
| 🟠 Orange | YCloud (the WhatsApp provider) |
| 🟢 Green | `app.py` + ngrok (Flask server) |
| 🟣 Purple | `bot/llm.py` + `bot/profiles` (LLM brain + persona) |
| 🟡 Yellow | `bot/memory.py` (in-RAM state, dies on restart) |
| 🟣 Light purple | `bot/store.py` — SQLite `data/bot.db` |
| 🩷 Pink | `bot/sheets.py` — Google Sheets sync |
| 🔴 Red | Failure / skip paths |

## The "no-cost" exits (no LLM call)

| Command | What happens | Where |
|---|---|---|
| `/reset`, `/clear` | Wipes `ConversationStore`, replies `cleared_text` | `app.py` |
| `/help`, `/start` | Replies `help_text` (profile string) | `app.py` |
| `/services`, `/pricing`, `/book` | Replies static profile text | `app.py` → profile |
| `/lead <business> \| <want> \| <budget>` | Parses fields, `store.save_lead()`, confirms | `app.py` → SQLite |
| `/leads` | `store.list_leads()`, renders list | `app.py` → SQLite |
| `/remind <time> [note]` | `store.add_reminder()`, worker fires within 24h | `app.py` → SQLite |
| `/sync` | `bot.sheets.sync_leads()` + `sync_conversations()` | `app.py` → Google Sheets |

Everything else goes through the LLM (OmniRoute → model `my`), and the exchange is persisted to `conversations` table + in-RAM `ConversationStore`.

## What dies on restart

| State | Location | Survives restart? |
|---|---|---|
| `ConversationStore` (last 20 msgs) | RAM | ❌ No |
| `SeenMessages` (dedup window) | RAM | ❌ No |
| `conversations` table | `data/bot.db` | ✅ Yes |
| `leads` table | `data/bot.db` | ✅ Yes |
| `reminders` table (pending) | `data/bot.db` | ✅ Yes — worker re-fires on boot |
| Synced flag (`synced = 0/1`) | `data/bot.db` | ✅ Yes — rows queued across restarts |
| Google Sheets content | Cloud | ✅ Yes — append-only |

## Google Sheets sync — how it works

```
SQLite data/bot.db          Google Sheets
─────────────────           ─────────────
leads table                 "Leads" tab
  synced = 0  ───────────►  append row
  synced = 1  (after)       (already there)

conversations table         "Conversations" tab
  synced = 0  ───────────►  append row
  synced = 1  (after)       (already there)
```

- **Background thread** polls every `SHEETS_SYNC_INTERVAL` seconds (default 60).
- **`/sync`** forces an immediate push (useful when you want to check the sheet right now).
- **Idempotent**: the `synced` flag prevents double-inserts across restarts.
- **Setup is one-time** (see `.env.example`): GCP service account → JSON key → share sheet as editor.

## YCloud webhook signature

`REQUIRE_SIGNATURE` is currently a no-op placeholder. When YCloud's signature scheme is confirmed in the console, implement it in `receive_webhook()` before the `payload` is accepted. Until then, the warning in the log is expected.
    L2 -->|no| L3
    L2 -->|yes| L4
    L4 --> S1
    S1 --> L4
    L4 --> L3
    L3 -->|model answer| R2

    P1 -. prompt and commands .-> L1
    M1 -. history .-> L1
    L1 -. saves turn .-> M1
    W4 -. reads and writes .-> M2

    R2 --> Y2
    Y2 --> A2

    L3 -. if down .-> F1[fallback text<br/>sent instead]
    F1 --> R2

    classDef phone fill:#e1f5ff,stroke:#01579b,color:#000
    classDef cloud fill:#fff3e0,stroke:#e65100,color:#000
    classDef app fill:#e8f5e9,stroke:#1b5e20,color:#000
    classDef llm fill:#f3e5f5,stroke:#4527a0,color:#000
    classDef mem fill:#fff9c4,stroke:#f57f17,color:#000
    classDef tool fill:#ede7f6,stroke:#5e35b1,color:#000
    classDef fail fill:#ffebee,stroke:#b71c1c,color:#000

    class A1,A2 phone
    class Y1,Y2 cloud
    class W1,W2,W3,W4,W5,C1,C2,C3,C4,R1,R2,N1 app
    class L1,L2,L3 llm
    class M1,M2 mem
    class L4,S1 tool
    class F1,Z1 fail
```

## Legend

| Color | Layer |
|---|---|
| 🔵 Blue | User's phone |
| 🟠 Orange | YCloud (the WhatsApp provider) |
| 🟢 Green | `app.py` + ngrok (your Flask server) |
| 🟣 Purple | `bot/llm.py` (the brain) |
| 🟡 Yellow | `bot/memory.py` + `bot/profiles` (state + persona) |
| ⚪ Light purple | Optional tool / lead store |
| 🔴 Red | Failure / skip paths |

## The two "no-cost" exits (no LLM call)

- `/reset`, `/clear` → just wipes `ConversationStore`, replies with `cleared_text`.
- `/help`, `/services`, `/hours` → replies with hardcoded profile strings.

Everything else goes through the LLM, and *only* if you add tools does it also hit the lead store.

## What dies on restart (dashed yellow)

- `ConversationStore` — full chat history, gone.
- `SeenMessages` — dedup window, gone.

Everything else (code, profile, `.env`, YCloud wiring, OmniRoute) is unchanged by a restart.
