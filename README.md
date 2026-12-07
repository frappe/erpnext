# M Prime Business Solution

## Open Source Technology Stack

| Business Need | Solution | Repository |
|--------------|------------|------------|
| Core ERP | ERPNext | https://github.com/frappe/erpnext |
| Real Estate | ERPNext + tenant_erpgulf | https://github.com/ERPGulf/tenant_erpgulf |
| Events | WSMaker | https://github.com/Francesco1968a/wsmaker |
| Investor Matchmaking | PitchNest | https://github.com/SudiptaPaul-31/PitchNest |
| Automation | Activepieces | https://github.com/activepieces/activepieces |
| Business Intelligence | Metabase | https://github.com/metabase/metabase |
| Authentication | Keycloak | https://github.com/keycloak/keycloak |

## Vision

M Prime Business Solution is building a Single Window Open Source Business Ecosystem integrating:

- Consulting
- Finance
- CRM
- Projects
- Real Estate
- Events
- Investor Network
- Automation
- Analytics
## Integration Layer

| Component | Technology | Repository |
| :--- | :--- | :--- |
| API Gateway | Kong Gateway | https://github.com/Kong/kong |
| API Security | JWT + OAuth2 | N/A |
| Webhooks | Activepieces | https://github.com/activepieces/activepieces |
| Event Bus (Future) | RabbitMQ | https://github.com/rabbitmq/rabbitmq-server |

*Architecture Flow: `ERPNext ↔ Kong Gateway ↔ WSMaker / PitchNest / OneAI`*

## Automation Layer

| Component | Technology | Repository |
| :--- | :--- | :--- |
| Workflow Automation | Activepieces | https://github.com/activepieces/activepieces |
| Scheduled Jobs | Activepieces | https://github.com/activepieces/activepieces |
| Email / WhatsApp / Lead Routing / Approvals | Activepieces | https://github.com/activepieces/activepieces |

## Data Warehouse & Analytics Layer

| Component | Technology | Repository |
| :--- | :--- | :--- |
| Reporting Database | PostgreSQL | https://github.com/postgres/postgres |
| ETL Pipelines | Activepieces | https://github.com/activepieces/activepieces |
| BI Platform & Dashboards | Metabase | https://github.com/metabase/metabase |

*Data Flow: `ERPNext / Real Estate / Events / PitchNest / Website / Mobile App / Marketing → PostgreSQL DW → Metabase / OneAI`*

## AI Intelligence Layer (M Prime OneAI)

The intelligence layer above all systems.

| Area | Capabilities |
| :--- | :--- |
| Finance | Cash flow analysis, revenue forecasting, expense analysis |
| CRM | Lead scoring, client insights, sales predictions |
| Real Estate | Property matching, investor matching, market insights |
| Events | Resource planning, cost estimation, attendance forecasting |
| Investor Platform | Startup scoring, investor recommendations, funding matches |

## Knowledge Management Layer

| Component | Technology | Repository |
| :--- | :--- | :--- |
| Documents | Nextcloud | https://github.com/nextcloud/server |
| Knowledge Base | Wiki.js | https://github.com/requarks/wiki |
| Object Storage | SeaweedFS | https://github.com/seaweedfs/seaweedfs |
| AI Knowledge Search | OneAI RAG | *Proprietary / Internal* |

*Purpose: Store contracts, proposals, investor documents, SOPs and property brochures for OneAI to retrieve answers via RAG.*

## Communication Layer

| Component | Technology | Repository |
| :--- | :--- | :--- |
| Internal Chat | Mattermost | https://github.com/mattermost/mattermost |
| Video Meetings | Jitsi Meet | https://github.com/jitsi/jitsi-meet |
| Email | ERPNext + SMTP | N/A |
| WhatsApp | WhatsApp Business API | N/A |

## Monitoring & DevOps Layer

| Component | Technology | Repository |
| :--- | :--- | :--- |
| Containers | Docker (Moby) | https://github.com/moby/moby |
| Monitoring | Grafana | https://github.com/grafana/grafana |
| Metrics | Prometheus | https://github.com/prometheus/prometheus |
| Logs | Loki | https://github.com/grafana/loki |
| Backup | PostgreSQL, database and file backups to separate storage | N/A |
| Orchestration (Future) | Kubernetes | https://github.com/kubernetes/kubernetes |

## 🗺️ Implementation Roadmap

* **Stage 1 (MVP):** ERPNext, tenant_erpgulf, WSMaker, Keycloak, Activepieces, Docker, Backups
* **Stage 2:** PitchNest, Kong Gateway, PostgreSQL Data Warehouse, Metabase
* **Stage 3:** OneAI Assistant, RAG Knowledge Base, Nextcloud, Wiki.js, SeaweedFS
* **Stage 4:** Mattermost, Jitsi Meet, Mobile Apps
* **Stage 5:** Grafana, Prometheus, Loki, Kubernetes, AI Predictions, Advanced BI

## 🏗️ Final Architecture Flow

```text
Users
│
▼
Keycloak (SSO & Security)
│
▼
Kong API Gateway
│
├── ERPNext
├── tenant_erpgulf
├── WSMaker
├── PitchNest
│
▼
Activepieces Automation
│
▼
PostgreSQL Data Warehouse
│
├── Metabase Analytics
└── M Prime OneAI
    │
    ├── Knowledge Base (Wiki.js)
    ├── Documents (Nextcloud)
    ├── SeaweedFS Storage
    ├── Mattermost
    └── Jitsi Meet
```
## Website

https://mprime.in
