---
description: Find and compare airline flights across all carriers (Google Flights plus Southwest, Frontier, Spirit, Breeze, Allegiant) in my Chrome browser
argument-hint: e.g. PIT ATL Wed Dec 16 morning nonstop, back Thu Dec 17 evening
---
Find commercial airline flights for: $ARGUMENTS

Use my own Chrome browser through the claude-in-chrome tools. There is no API key and no paid service. Times are US Eastern unless an airport is in another zone; show local times and label the zone.

## Rules
- **Look, don't book.** Never sign in, never enter names, contact details, loyalty numbers or payment details, and never click a purchase, hold or "continue to payment" button. Stop at the fare list.
- Don't trigger alert or confirm dialogs, and close cookie or promo pop-ups with their close button only.
- If a site shows a CAPTCHA or "unusual traffic" page, or blocks the search, don't try to get around it. Note it in the results and give me the direct link to check myself.
- Open new tabs for this search; don't reuse my existing tabs. Close the tabs you opened when you're done.
- Report prices exactly as shown, with the time you saw them. Fares change minute to minute.

## Steps
1. **Load the browser tools in one ToolSearch call:**
   `select:mcp__claude-in-chrome__tabs_context_mcp,mcp__claude-in-chrome__tabs_create_mcp,mcp__claude-in-chrome__navigate,mcp__claude-in-chrome__get_page_text,mcp__claude-in-chrome__find,mcp__claude-in-chrome__computer,mcp__claude-in-chrome__read_page,mcp__claude-in-chrome__tabs_close_mcp`
   Then call tabs_context_mcp.
2. **Work out the search:**
   - origin and destination airports, and any nearby alternates if I'm flexible
   - dates, and time-of-day windows. Use morning = 5 AM–noon, afternoon = noon–5 PM, evening/night = 5 PM–midnight.
   - nonstop or connections, and passenger count (default 1 adult, economy)
   - trip type: if a return is given, search each direction **one-way** and also as a **round trip**. Legacy carriers sometimes price a round trip below two one-ways.
3. **Google Flights** (the broadest coverage):
   - Open `https://www.google.com/travel/flights?q=<url-encoded query>&curr=USD&hl=en`, with a plain-English query such as "one way flights from PIT to ATL on 2026-12-16 nonstop".
   - Read the results with get_page_text. Expand "Other departing flights" or "View more flights" if there's a button for it.
   - For each flight, capture: airline, flight number (if shown), depart and arrive times, duration, stops, price and fare type (Basic or Main).
   - Do the same for the return, and for the round trip.
4. **Check the carriers Google may miss or misprice** on this route. Run each search on the airline's own site:
   - **Southwest** (southwest.com): one-way search, read all fare columns.
   - **Frontier** (flyfrontier.com), **Spirit** (spirit.com), **Breeze** (flybreeze.com), **Allegiant** (allegiantair.com), **Sun Country**, **Avelo**: only if they serve either airport. Check the route map or a quick search, and skip carriers that don't fly the route.
   - Note whether the low-cost carriers' price includes a carry-on or a checked bag.
5. **Add bag and seat costs** so the totals compare fairly:
   - For each carrier, read the current carry-on and first-checked-bag fee from its site or the fare details. Don't rely on remembered fees.
   - State what I'd actually pay for (a) a personal item only, (b) plus a carry-on, and (c) plus one checked bag.
6. **Answer in chat:**
   - **One table per direction** that fits my time window: airline · flight · depart → arrive · nonstop? · fare (type) · fare with carry-on · fare with 1 checked bag · source. Sort it by total with a carry-on.
   - **The flights just outside my window** if they're much cheaper or the only options.
   - **Round trip vs two one-ways:** which is cheaper, and by how much.
   - **My pick:** the best overall choice (price, timing, reliability, change/cancel flexibility, late-night return risk), plus the cheapest choice if it's different. Note any basic-economy catches (no changes, last to board, no seat choice).
   - **Direct links** to book each pick, and the time the prices were checked.
   - **Gaps:** any site that blocked the search or that I should check myself.
7. Close the tabs you opened.
