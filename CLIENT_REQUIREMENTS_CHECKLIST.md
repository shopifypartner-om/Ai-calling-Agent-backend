# Client Requirements Checklist
## What We Need From You (Wellness Forever)

**Project:** AI Voice Calling Agent  
**Date:** February 2026  

---

## ✅ Items Required From Client

### 1. API Credentials & Accounts

| Item | Required | Description | Provided |
|------|----------|-------------|----------|
| **Twilio Account** | Yes | Account SID, Auth Token, Phone Number | ☐ |
| **OpenAI API Key** | Yes | With Realtime API access enabled | ☐ |
| **Pinecone Account** | Yes | API Key for vector database | ☐ |
| **AssemblyAI API Key** | Optional | For enhanced transcription | ☐ |

**Questions for Client:**
- [ ] Do you have existing Twilio/OpenAI accounts, or should we create new ones?
- [ ] What is your budget for API costs (~₹20,000/month for 1000 calls)?
- [ ] Who will own/manage these API accounts?

---

### 2. Phone Number Configuration

| Item | Required | Description | Provided |
|------|----------|-------------|----------|
| **Outbound Caller Number** | Yes | Twilio number for making calls TO customers | ☐ |
| **Inbound Number** | Yes | Twilio number for receiving calls FROM customers | ☐ |
| **Caller ID Display** | Yes | What name/number should show to customers? | ☐ |

> ⚠️ **Note:** This solution supports **BOTH Inbound & Outbound** calling:
> - **Outbound:** AI calls customers (e.g., order confirmations, reminders, follow-ups)
> - **Inbound:** Customers call AI hotline (e.g., order status, product inquiries, support)

**Questions for Client:**
- [ ] Should we purchase new Twilio numbers or use existing?
- [ ] Do you need India (+91) numbers specifically?
- [ ] Same number for inbound/outbound or separate numbers?
- [ ] What should caller ID display as? (e.g., "Wellness Forever Support")

---

### 3. Knowledge Base Content

| Item | Required | Description | Provided |
|------|----------|-------------|----------|
| **Product Catalog PDF** | Yes | Medicine/product listing | ☐ |
| **FAQ Document** | Yes | Common customer questions & answers | ☐ |
| **Order Status Templates** | Yes | Response templates for order queries | ☐ |
| **Refund/Return Policy** | Yes | Policy document for AI reference | ☐ |
| **Escalation Guidelines** | Yes | When to transfer to human agent | ☐ |

**Questions for Client:**
- [ ] Which documents should the AI have access to?
- [ ] Are there confidential documents the AI should NOT reference?
- [ ] How frequently will knowledge base need updates?

---

### 4. Business Rules & Workflows

| Decision | Options | Client Choice |
|----------|---------|---------------|
| **Default Language** | Hindi / English / Both | _____________ |
| **Customer Verification** | Phone number / Order ID / Name | _____________ |
| **Auto-Disconnect Timeout** | 5s / 10s / 15s after farewell | _____________ |
| **Max Call Duration** | 3 min / 5 min / 10 min / No limit | _____________ |

**Questions for Client:**
- [ ] What customer details should AI verify before sharing order info?
- [ ] When should AI transfer to human pharmacist?
- [ ] What phrases indicate urgent escalation?
- [ ] Operating hours? (or 24/7?)

---

### 5. Integration Requirements

| Integration | Required | Details Needed | Provided |
|-------------|----------|----------------|----------|
| **Order Management API** | Optional | API endpoint to fetch real order status | ☐ |
| **CRM System** | Optional | To log call outcomes | ☐ |
| **Customer Database** | Optional | For identity verification | ☐ |

**Questions for Client:**
- [ ] Do you have existing APIs for order lookup?
- [ ] Can we get API access/documentation?
- [ ] Which CRM do you use (Salesforce, Zoho, custom)?

---

### 6. AI Voice & Personality

| Configuration | Options | Client Choice |
|---------------|---------|---------------|
| **Voice Type** | Alloy / Echo / Nova / Shimmer / Onyx | _____________ |
| **Speaking Speed** | Slow / Normal / Fast | _____________ |
| **Tone** | Formal / Friendly / Professional | _____________ |
| **Brand Name Pronunciation** | "Wellness Forever" exact phrasing | _____________ |

**Questions for Client:**
- [ ] Should AI introduce as "Wellness Forever" or different name?
- [ ] Preferred greeting script?
- [ ] Preferred closing script?
- [ ] Any words/phrases to avoid?

---

### 7. Compliance & Legal

| Item | Required | Status |
|------|----------|--------|
| **Call Recording Consent** | Yes | Does AI need to announce recording? ☐ |
| **Data Retention Policy** | Yes | How long to store transcripts? _____________ |
| **HIPAA Compliance** | Review | Healthcare data handling requirements ☐ |
| **Privacy Policy Update** | Review | Customer notification of AI calls ☐ |

**Questions for Client:**
- [ ] Is call recording consent required in your region?
- [ ] What is your data retention policy for call logs?
- [ ] Do customers need to be informed they're speaking to AI?
- [ ] Legal team approval for AI voice interactions?

---

### 8. Testing & Go-Live

| Item | Required | Details | Provided |
|------|----------|---------|----------|
| **Test Phone Numbers** | Yes | 2-3 numbers for internal testing | ☐ |
| **Test Scenarios** | Yes | List of queries to test | ☐ |
| **Pilot User Group** | Recommended | Initial customers for soft launch | ☐ |
| **Go-Live Date** | Yes | Target launch date | _____________ |

**Questions for Client:**
- [ ] Who are the internal testers?
- [ ] When do you want to start pilot testing?
- [ ] What is the target go-live date?
- [ ] Rollback criteria if issues arise?

---

### 9. Infrastructure (For Production)

| Item | Required | Provided By |
|------|----------|-------------|
| **Cloud Hosting** | Yes | Client / We Provide | _____________ |
| **Domain Name** | Yes | For webhook URLs | _____________ |
| **SSL Certificate** | Yes | For secure connections | _____________ |
| **Monitoring Tools** | Recommended | Client has existing? | _____________ |

**Questions for Client:**
- [ ] Do you have AWS/GCP/Azure account?
- [ ] Will you provide hosting or should we?
- [ ] IT team contact for deployment coordination?

---

### 10. Support & Maintenance

| Decision | Options | Client Choice |
|----------|---------|---------------|
| **Support Hours** | Business hours / 24x7 / On-call | _____________ |
| **SLA Level** | Standard / Premium | _____________ |
| **Update Frequency** | Weekly / Monthly / As needed | _____________ |
| **Training Required** | Admin training / User training | _____________ |

**Questions for Client:**
- [ ] Who will manage day-to-day operations?
- [ ] Who should receive system alerts?
- [ ] Do you need admin dashboard training?

---

## 📋 Summary: Minimum Required Items

| # | Item | Priority | Status |
|---|------|----------|--------|
| 1 | Twilio credentials OR budget approval | **CRITICAL** | ☐ |
| 2 | OpenAI API key with Realtime access | **CRITICAL** | ☐ |
| 3 | Knowledge base documents (PDFs) | **CRITICAL** | ☐ |
| 4 | Default language decision | **HIGH** | ☐ |
| 5 | Customer verification rules | **HIGH** | ☐ |
| 6 | Escalation guidelines | **HIGH** | ☐ |
| 7 | Test phone numbers | **HIGH** | ☐ |
| 8 | Legal/compliance approval | **HIGH** | ☐ |
| 9 | AI voice/greeting preferences | **MEDIUM** | ☐ |
| 10 | Go-live date | **MEDIUM** | ☐ |

---

## 📅 Next Steps

1. **Client to review** this checklist
2. **Schedule call** to discuss requirements
3. **Client provides** credentials & documents
4. **We configure** demo environment
5. **Demo walkthrough** with client team
6. **Testing phase** with client feedback
7. **Production deployment** planning

---

## 📞 Contact for Questions

Please reach out with any clarifications needed on the above items.

---

*Checklist Version 1.0*
