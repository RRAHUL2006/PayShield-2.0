# Phase 4.3 — AI Analytics Assistant

## What this phase adds

PayShield now includes an in-app assistant interface. A user can ask natural-language questions about operational data already stored by PayShield. The React page calls the existing FastAPI endpoint:

`GET /api/assistant/ask?question=<url-encoded-question>`

The assistant currently supports deterministic, rule-based intent detection and parameterized SQL queries / provider recommendation functions. It is **not an LLM**, does not execute arbitrary SQL, and does not connect to an external AI provider. This keeps answers grounded in the sandbox database and makes the behavior explainable in an interview.

## Supported question families

- Overall payment counts and success rate: “How many payments do we have?”
- Today's payment counts: “How many payments were successful today?”
- Successful and refunded volume: “What is our successful payment volume?”
- Failure analysis: “What are the most common payment failures?”
- Provider recommendations: “Which provider is fastest?”, “Which provider is cheapest?”, “Which provider is most reliable?”
- Balanced provider recommendation: “Which provider should we use?”

The endpoint has a question length limit of 300 characters. Unsupported wording may fall back to the general payment summary, so use the examples above for the demo.

## How to run

From the project root (the folder containing `docker-compose.yml`):

```powershell
docker compose up --build
```

Open:
- Frontend: http://localhost:5173
- API documentation: http://localhost:8000/docs
- Assistant API example: http://localhost:8000/api/assistant/ask?question=How%20many%20payments%20do%20we%20have

Keep the Compose terminal running while using the application.

## How to test in the UI

1. Open **AI Analytics Assistant** in the left navigation.
2. Click a suggested question such as “How many payments do we have?”
3. Confirm an answer appears, together with its source.
4. Expand **View supporting data** to inspect the returned structured data.
5. Ask “Which provider is fastest?” and verify the response uses the provider simulator metrics.
6. Ask a question about failures and verify it uses recorded failure reasons.

## Architecture

```text
React AI Analytics Assistant
        |
        | GET /api/assistant/ask?question=...
        v
FastAPI intent classifier
        |
        +--> PostgreSQL payments table
        +--> PostgreSQL failure_reasons table
        +--> provider recommendation engine
        |
        v
Answer + source + supporting data
        |
        v
React chat response
```

## Important limitations

- This is an analytics assistant, not an autonomous agent.
- It is deterministic and rule-based, not a generative AI model.
- It is read-only: it does not create, refund, retry, or route a payment.
- It only answers the supported question families above.
- Provider values are simulated teaching data. No real bank, UPI network, or payment processor is connected.
- The assistant's database results reflect the current sandbox data, not real merchant financial records.

## Interview explanation

**What did you build?**  
“I built an in-app payment analytics assistant. The React chat interface sends a question to a FastAPI endpoint. The backend identifies the question category, reads the relevant PostgreSQL tables or invokes the provider-ranking function, and returns an answer with its source and structured supporting data.”

**Why not allow generated SQL?**  
“Allowing arbitrary model-generated SQL would create security and correctness risks. For this prototype I used fixed, reviewed query templates and a small set of supported intents. A production version could add a constrained semantic layer, authorization checks, query limits, audit logging and a model that can only select from approved tools.”

**Is this ChatGPT or an LLM?**  
“No. It is a deterministic, rule-based assistant. It demonstrates the product workflow and data integration without claiming to use a trained language model.”

## Phase 4.3 glossary additions

- **Intent detection:** classifying a user's question into a supported task, such as payment summary or provider comparison.
- **Grounded answer:** an answer supported by retrieved application data.
- **Read-only analytics:** queries data without changing payment or merchant records.
- **Semantic layer:** a controlled mapping between business questions and approved metrics / queries.
- **Data provenance:** identifying the source table or service behind an answer.
- **Parameterized query:** SQL that passes values separately from SQL text to reduce injection risk.
