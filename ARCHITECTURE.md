# M Prime Architecture

## Single Window Ecosystem

Users
↓
Keycloak (Single Sign-On)
↓
M Prime Portal
├── ERPNext
│   ├── Finance
│   ├── CRM
│   ├── Projects
│   └── Consulting
│
├── Real Estate
│   └── tenant_erpgulf
│
├── Event Management
│   └── WSMaker
│
├── Investor Network
│   └── PitchNest
│
├── Automation
│   └── Activepieces
│
└── Analytics
    └── Metabase

## Infrastructure

- Ubuntu Server 24.04 LTS
- Docker
- Nginx
- SSL
- PostgreSQL / MariaDB

## Domains

- mprime.in
- erp.mprime.in
- auth.mprime.in
- dashboard.mprime.in
- automate.mprime.in
- investor.mprime.in
- events.mprime.in
