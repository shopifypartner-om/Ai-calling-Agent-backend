# Wellness Forever AI Voice Calling Agent
## Client Demo Documentation

**Document Version:** 1.0  
**Prepared For:** Client Demo Presentation  
**Date:** February 2026  
**Prepared By:** Business Analyst Team  

---

## 📋 Executive Summary

This document provides a comprehensive overview of the **AI Voice Calling Agent** developed for **Wellness Forever's Customer Support Services**. The solution enables automated, intelligent voice conversations with customers for handling medicine orders, order status inquiries, product information, and customer service requests.

The system leverages cutting-edge AI and cloud technologies to deliver human-like phone conversations with real-time understanding and response capabilities.

---

## 🎯 Business Objectives

| Objective | Description |
|-----------|-------------|
| **Reduce Call Center Load** | Automate routine customer inquiries (order status, delivery updates, FAQs) |
| **24/7 Availability** | Provide round-the-clock customer support without human agents |
| **Cost Optimization** | Reduce operational costs associated with human call center agents |
| **Improved Response Time** | Instant responses to common customer queries |
| **Scalability** | Handle multiple concurrent calls without quality degradation |
| **Consistent Experience** | Ensure standardized, professional customer interactions |

---

## 🏗️ System Architecture Overview

### High-Level Architecture

```
┌─────────────────────────────────────────────────────────────────────────────┐
│                            CUSTOMER JOURNEY FLOW                            │
├─────────────────────────────────────────────────────────────────────────────┤
│                                                                             │
│   ┌──────────┐    ┌───────────┐    ┌──────────────┐    ┌────────────────┐  │
│   │ Customer │───▶│  Twilio   │───▶│  FastAPI     │───▶│ OpenAI GPT-4o  │  │
│   │  Phone   │◀───│  Voice    │◀───│  Backend     │◀───│ Realtime API   │  │
│   └──────────┘    └───────────┘    └──────────────┘    └────────────────┘  │
│                                            │                                │
│                                            ▼                                │
│                          ┌─────────────────────────────────┐                │
│                          │    Knowledge Base (Pinecone)    │                │
│                          │    RAG Context Retrieval        │                │
│                          └─────────────────────────────────┘                │
│                                            │                                │
│                                            ▼                                │
│                          ┌─────────────────────────────────┐                │
│                          │   AssemblyAI Transcription      │                │
│                          │   Real-time Speech-to-Text      │                │
│                          └─────────────────────────────────┘                │
│                                                                             │
└─────────────────────────────────────────────────────────────────────────────┘
```

### Detailed Data Flow

```
┌────────────────────────────────────────────────────────────────────────────┐
│                        REAL-TIME VOICE PROCESSING FLOW                      │
├────────────────────────────────────────────────────────────────────────────┤
│                                                                            │
│  1. CUSTOMER SPEAKS                                                        │
│     └──▶ Twilio captures audio via Media Streams (WebSocket)              │
│           └──▶ Audio sent as μ-law encoded G.711 packets                  │
│                                                                            │
│  2. SPEECH PROCESSING (PARALLEL)                                           │
│     ├──▶ AssemblyAI: Real-time transcription (STT)                        │
│     │    └──▶ User speech logged to transcript                            │
│     └──▶ OpenAI: Voice Activity Detection (VAD)                           │
│          └──▶ Detects when user stops speaking                            │
│                                                                            │
│  3. CONTEXT RETRIEVAL                                                      │
│     └──▶ User query embedded using OpenAI text-embedding-3-large          │
│          └──▶ Pinecone vector search for relevant context                 │
│               └──▶ Top-K matching documents retrieved                     │
│                                                                            │
│  4. RESPONSE GENERATION                                                    │
│     └──▶ OpenAI GPT-4o Realtime generates contextual response             │
│          └──▶ Response audio streamed back via WebSocket                  │
│                                                                            │
│  5. CUSTOMER HEARS RESPONSE                                                │
│     └──▶ Twilio converts audio and plays to customer                      │
│          └──▶ Assistant speech logged to transcript                       │
│                                                                            │
└────────────────────────────────────────────────────────────────────────────┘
```

---

## 🛠️ Technology Stack

### Core Technologies

| Component | Technology | Purpose | Version |
|-----------|------------|---------|---------|
| **Backend Framework** | FastAPI | High-performance async web server | 0.115.0 |
| **Telephony** | Twilio Voice + Media Streams | Call handling & audio streaming | 9.0.1 |
| **AI Conversational Engine** | OpenAI GPT-4o Realtime API | Voice generation & understanding | Latest |
| **Speech Recognition** | AssemblyAI Streaming | Real-time user speech transcription | 0.35.0 |
| **Vector Database** | Pinecone | RAG-based knowledge retrieval | 4.1.0 |
| **Web Server** | Uvicorn | ASGI server for async operations | 0.30.1 |
| **Language** | Python | Primary development language | 3.10+ |

### Supporting Libraries

| Library | Purpose |
|---------|---------|
| **websockets** | Bidirectional WebSocket communication |
| **PyPDF2** | PDF document text extraction |
| **python-dotenv** | Environment configuration management |
| **httpx** | Async HTTP client |
| **aiofiles** | Async file operations |

---

## ⚙️ Third-Party Integrations

### 1. Twilio Voice & Media Streams

**Purpose:** Telephony infrastructure for making/receiving calls

**Capabilities Used:**
- Outbound calling (`/make-call` endpoint)
- Inbound call handling (`/incoming-call` webhook)
- Real-time media streaming via WebSockets
- Call termination and management

**Configuration Required:**
| Parameter | Description |
|-----------|-------------|
| `TWILIO_ACCOUNT_SID` | Twilio account identifier |
| `TWILIO_AUTH_TOKEN` | Authentication token |
| `TWILIO_CALLER_NUMBER` | Registered phone number for outbound calls |
| `PUBLIC_URL` | Webhook URL (ngrok/production domain) |

**Cost Considerations:**
- Per-minute charges for calls
- Media streaming charges
- Phone number rental fees

---

### 2. OpenAI GPT-4o Realtime API

**Purpose:** Core AI engine for voice conversation

**Capabilities Used:**
- Real-time speech-to-text (input)
- Natural language understanding
- Contextual response generation
- Real-time text-to-speech (output)
- Voice Activity Detection (VAD)

**Configuration:**
| Parameter | Description |
|-----------|-------------|
| `OPENAI_API_KEY` | API authentication key |
| `REALTIME_MODEL` | Model identifier (`gpt-4o-realtime-preview`) |

**Voice Configuration:**
- Voice: "alloy" (configurable)
- Audio format: G.711 μ-law (telephony compatible)
- Temperature: 0.6 (balanced creativity/consistency)

**Cost Considerations:**
- Token-based pricing for input/output
- Audio processing charges

---

### 3. Pinecone Vector Database

**Purpose:** RAG (Retrieval-Augmented Generation) for contextual knowledge

**Capabilities Used:**
- Vector storage for embedded documents
- Semantic similarity search
- Real-time context retrieval during calls

**Configuration:**
| Parameter | Description |
|-----------|-------------|
| `PINECONE_API_KEY` | API authentication |
| `PINECONE_INDEX` | Index name (`ai-calling-assistant`) |
| `PINECONE_ENV` | Region (`us-east-1`) |
| `PINECONE_ENABLED` | Feature toggle |

**Index Specifications:**
- Dimension: 3072 (OpenAI text-embedding-3-large)
- Metric: Cosine similarity
- Cloud: AWS Serverless

**Knowledge Ingestion:**
- PDF documents from `/docs` folder
- Automatic chunking (2000 chars, 200 overlap)
- Batch embedding generation

---

### 4. AssemblyAI Streaming

**Purpose:** High-accuracy user speech transcription

**Capabilities Used:**
- Real-time streaming transcription
- Turn detection and formatting
- Low-latency processing

**Configuration:**
| Parameter | Description |
|-----------|-------------|
| `ASSEMBLYAI_API_KEY` | API authentication |

**Audio Specifications:**
- Sample rate: 8000 Hz (Twilio standard)
- Encoding: PCM μ-law
- Buffer size: 100ms chunks

**Benefits Over OpenAI Transcription:**
- Higher accuracy in noisy environments
- Better handling of accents
- Formatted turn detection

---

## 📊 Features & Capabilities

### Implemented Features

| Feature | Description | Status |
|---------|-------------|--------|
| **Outbound Calling** | Initiate calls to customers | ✅ Live |
| **Inbound Call Handling** | Receive and process incoming calls | ✅ Live |
| **Full-Duplex Audio** | Simultaneous speak/listen capability | ✅ Live |
| **RAG Context Retrieval** | Knowledge-based responses | ✅ Live |
| **Real-time Transcription** | Live speech-to-text via AssemblyAI | ✅ Live |
| **Auto-Disconnect** | Smart call ending detection | ✅ Live |
| **Transcript Logging** | Complete call history | ✅ Live |
| **Web Call UI** | Browser-based call initiation | ✅ Live |
| **PDF Knowledge Ingestion** | Automatic document processing | ✅ Live |
| **Interruption Handling** | User can interrupt AI responses | ✅ Live |

### Business Flow Support (Based on Architecture)

According to the provided architecture diagram, the system supports:

| Journey Option | Description | AI Handling |
|----------------|-------------|-------------|
| **1. Place an Order** | Home delivery ordering | Context-based guidance |
| **2. Medicine/Product Inquiry** | Product information | Knowledge base lookup |
| **3. Order Status** | Check existing orders | API integration ready |
| **4. Delivery Issues** | Problem resolution | Escalation to pharmacist |
| **5. Refund/Replacement** | Return processing | Status tracking |
| **6. Something Else** | General inquiries | Free-form conversation |

---

## 🔐 Security & Compliance

### Security Measures

| Measure | Implementation |
|---------|----------------|
| **API Key Security** | All credentials stored in `.env` file, excluded from git |
| **Secure WebSockets** | All communication via `wss://` (TLS encrypted) |
| **No Credential Logging** | Sensitive data never logged |
| **Environment Isolation** | Separate config per deployment environment |

### Data Handling

| Data Type | Retention | Security |
|-----------|-----------|----------|
| Call Audio | Not stored | Processed in real-time only |
| Transcripts | Stored locally | `/transcripts` folder |
| Knowledge Base | Pinecone hosted | Encrypted at rest |
| API Credentials | Environment variables | Never committed to code |

### Compliance Considerations

- **HIPAA:** Healthcare data handling requires additional safeguards
- **PCI-DSS:** If payment processing added, compliance needed
- **GDPR/Data Privacy:** Transcript retention policies required

---

## 📁 Project Structure

```
ai_calling_agent_twilio_openai-main/
│
├── app.py                          # Main application server (1251 lines)
│   ├── FastAPI endpoints
│   ├── Twilio webhook handlers
│   ├── OpenAI Realtime integration
│   ├── Pinecone RAG logic
│   ├── Auto-disconnect detection
│   └── Transcript logging
│
├── twilio_assemblyai_transcriber.py # AssemblyAI integration (228 lines)
│   ├── TwilioUserTranscriber class
│   ├── Audio streaming/buffering
│   └── Speech callback handling
│
├── call_page.html                   # Web UI for making calls
│   └── Country code dropdown
│
├── requirements.txt                 # Python dependencies
│
├── .env                             # Configuration (not in repo)
│   ├── API keys
│   ├── Twilio credentials
│   └── Feature toggles
│
├── docs/                            # Knowledge base documents
│   └── Wellness_Forever_AI_Call_Support_Enterprise_Demo.pdf
│
├── transcripts/                     # Call transcript storage
│   └── {stream_sid}_CALL.txt
│
└── README.md                        # Technical documentation
```

---

## 🌐 API Endpoints

### Core Endpoints

| Endpoint | Method | Purpose |
|----------|--------|---------|
| `/` | GET | Health check / landing page |
| `/make-call` | GET/POST | Initiate outbound call |
| `/outgoing-call` | GET/POST | Twilio webhook for outbound |
| `/incoming-call` | GET/POST | Twilio webhook for inbound |
| `/media-stream` | WebSocket | Real-time audio streaming |

### Management Endpoints

| Endpoint | Method | Purpose |
|----------|--------|---------|
| `/call-ui` | GET | Web interface for calling |
| `/ingest` | GET/POST | Process and upload documents to Pinecone |
| `/transcripts` | GET | List all call transcripts |
| `/transcripts/{call_sid}` | GET | Get specific transcript |
| `/check-index` | GET | Pinecone index health check |
| `/debug/ask` | GET | Test RAG context retrieval |

---

## 📝 AI Assistant Behavior (System Prompt)

The AI assistant is configured to act as **Wellness Forever's professional voice assistant** with the following rules:

1. **Greeting:** Polite introduction from Wellness Forever
2. **Default Language:** Hindi (until user requests change)
3. **Identity Verification:** Confirm customer before sharing order info
4. **Knowledge-Based Responses:** Use only provided context for answers
5. **No Fabrication:** Never invent order details, timelines, or medical advice
6. **Escalation:** Offer pharmacist/human support when needed
7. **Tone:** Concise, clear, empathetic, and professional
8. **Handling Frustration:** Calm response with appropriate apologies
9. **Turn-Taking:** Wait for customer to finish speaking
10. **Call Closure:** Polite thank-you statement

---

## 📈 Demo Scenarios

### Scenario 1: Order Status Inquiry

```
Customer: "Hello, I want to know about my order status"
AI: [Greets in Hindi, confirms identity, retrieves order context from Pinecone]
AI: "Your order #12345 is currently in transit and expected to be delivered tomorrow by 6 PM"
```

### Scenario 2: Medicine Inquiry

```
Customer: "Do you have Paracetamol 500mg available?"
AI: [Searches knowledge base for product info]
AI: "Yes, Paracetamol 500mg is available. Would you like me to help you place an order?"
```

### Scenario 3: Escalation Flow

```
Customer: "I received the wrong medicine"
AI: [Recognizes issue requiring human intervention]
AI: "I apologize for the inconvenience. Let me connect you with our pharmacist for immediate assistance."
```

---

## ⚡ Key Metrics & Performance

### Technical Specifications

| Metric | Value |
|--------|-------|
| **Response Latency** | ~200-500ms (end-to-end) |
| **Audio Quality** | 8kHz μ-law (telephony standard) |
| **Concurrent Calls** | Limited by Twilio/OpenAI quotas |
| **Transcript Storage** | Local filesystem (configurable) |
| **Knowledge Chunks** | 2000 chars with 200 char overlap |
| **Context Retrieval** | Top 3 matches (configurable) |

### Operational Requirements

| Requirement | Specification |
|-------------|---------------|
| **Server** | Python 3.10+ with async support |
| **Networking** | Public HTTPS endpoint (ngrok/domain) |
| **Memory** | Minimum 2GB recommended |
| **Bandwidth** | ~100 Kbps per concurrent call |

---

## 💰 Cost Considerations

### API Costs (Estimated)

| Service | Cost Model | Approximate Rate |
|---------|------------|------------------|
| **Twilio Voice** | Per minute | $0.013/min outbound |
| **OpenAI Realtime** | Per token + audio | ~$0.06/min (estimated) |
| **Pinecone** | Per vector + query | Serverless free tier available |
| **AssemblyAI** | Per audio hour | ~$0.37/hour |

### Monthly Estimates (Example: 1000 calls × 3 min average)

| Service | Estimated Cost |
|---------|----------------|
| Twilio | ~$39 |
| OpenAI | ~$180 |
| AssemblyAI | ~$18 |
| Pinecone | Free tier/minimal |
| **Total** | **~$237/month** |

*Note: Costs vary based on usage patterns and API pricing changes*

---

## 🚀 Deployment Requirements

### For Demo Environment

1. **Ngrok** for public URL tunneling
2. **Python virtual environment** with dependencies
3. **Valid API credentials** (Twilio, OpenAI, Pinecone, AssemblyAI)
4. **Twilio phone number** with voice capabilities

### For Production Environment

1. **Cloud hosting** (AWS/GCP/Azure)
2. **Load balancer** for high availability
3. **CDN** for static assets
4. **Monitoring/logging** infrastructure
5. **Database** for transcript persistence (optional)
6. **CI/CD pipeline** for deployments

---

## 📋 Pre-Demo Checklist

- [ ] All API keys configured in `.env`
- [ ] Ngrok/public URL active and configured
- [ ] Knowledge documents uploaded to `/docs`
- [ ] Pinecone index populated (`/ingest` called)
- [ ] Test call completed successfully
- [ ] Transcript generated and readable
- [ ] Web UI (`/call-ui`) accessible

---

## 🎯 Future Enhancements (Roadmap)

| Enhancement | Priority | Description |
|-------------|----------|-------------|
| **Order API Integration** | High | Real-time order lookup via backend API |
| **Multi-language Support** | High | Automatic language detection |
| **Call Analytics Dashboard** | Medium | Real-time metrics and insights |
| **CRM Integration** | Medium | Salesforce/custom CRM sync |
| **WhatsApp Channel** | Medium | Multi-channel support |
| **Sentiment Analysis** | Low | Real-time emotion detection |
| **Call Quality Scoring** | Low | Automated QA metrics |

---

## 📞 Support & Contact

For technical questions or demo support, please contact the development team.

---

*Document End*
