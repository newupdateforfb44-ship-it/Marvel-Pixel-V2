# 🔥 Ultimate Undress Telegram Bot

A credit-based Telegram bot powered by AI. Users redeem activation codes
(8 credits = 4 undresses), send photos, and receive results.

## 💰 Credit Economy
| Item | Value |
|---|---|
| 1 Undress | 2 credits |
| 1 Activation Code | 8 credits (= 4 undresses) |
| Failed processing | Auto-refund 💎 |

## 🔑 Activation Codes
- Format: `MVP-XXXXXXXXXXX` (11 alphanumeric chars)
- Guaranteed unique — never repeated, stored in Redis permanently
- One-time use only
- Generated from the **Admin Panel** (custom amount) or **Quick-Gen** button
- Users buy them via the **store website link** or by **contacting the admin**

## 🛡 Admin Panel (`/admin`)
- 📊 Total users & code statistics (accurate usage tracking)
- ➕ Generate activation codes (choose credits + quantity)
- ⚡ Quick-Gen 8-credit code instantly
- 🔍 Check any code (status, credits, who used it, when)
- 📈 Credit usage metrics
- 💳 Add/remove credits from any user
- 📢 Broadcast messages to all users

## 🚀 Quick Start

1. Clone the repo
2. `cp .env.example .env` and fill in your values
3. Install dependencies:
   ```bash
   pip install -r requirements.txt
   
