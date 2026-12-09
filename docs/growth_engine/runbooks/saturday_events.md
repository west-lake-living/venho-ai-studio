# Saturday slot: real weekend events (policy + runbook)

Decided by Harry on 2026-12-09, after the generic posts for 12/12 ("triển lãm") and 19/12.

## Rule

1. **A real event is required.** The Saturday slot (cadence lane `special`) is a real culture or sport event in Hanoi, preferably near Tây Hồ. It must take place on the Saturday or Sunday of that same week.
2. **What a candidate must carry.** Each candidate has a name, date, time, venue, source link and distance to the hotel. A field the source does not give is shown as missing; it is never guessed.
3. **Brand safety.** Politics, military and sensitive religion are excluded. The terms are in `config/projects/venho_hotel/research/saturday_events.yaml` under `blocked_terms`, together with the extraction category.
4. **Write only after approval.** The post is written only after Harry approves the event on VENHO OS. Harry's approval is the `verified_by_human` record in `candidate_decisions`. The fast lane (hourly :40) writes the post within the hour after approval. Nothing is drafted weeks ahead.
5. **The caption states the verified facts.** It must give the event's name, date, time and venue, and must not invent a schedule or a ticket price. Review shows a warning when one of these is missing or when a price appears that the source does not have. Approval is refused (`ERR_GC2_FACT_EXPIRED`) when the event no longer falls on the slot's weekend.
6. **No approved event by 12:00 Thursday.** Harry gets a Telegram message. The system never writes a generic post on its own. Harry chooses one of:
   - `venho-engine saturday skip --date YYYY-MM-DD --reason ... --operator-confirmed skip:YYYY-MM-DD`: no post.
   - `venho-engine saturday fallback --date YYYY-MM-DD --reason ... --operator-confirmed fallback:YYYY-MM-DD`: a general weekend post. Review marks it **DỰ PHÒNG**.

## Schedule (jobs lane, ICT)

| Task | When | Paid | Runs while paused |
|---|---|---|---|
| `weekend-scan-mon` | Monday 07:00 | Tavily (max 6 queries) + 1 Gemini call | no |
| `weekend-scan-thu` | Thursday 07:00 | same | no |
| `weekend-check-thu` | Thursday 12:00 | none | yes |

The scan proposes at most 8 new candidates, nearest first. It does not run again once Harry has chosen skip or fallback for that week. An event found again later is not proposed a second time.

## Sources

The sources are configured in `saturday_events.yaml`:
- **Tavily search:** paid.
- **Google News RSS:** includes Hanoi Times through `site:`, because its own RSS returns 401.
- **RSS feeds:** VnExpress Giải trí, VnExpress Thể thao, Hà Nội Mới Văn hóa.
- **Official page:** the Tây Hồ ward culture page.

Distance is straight-line from the hotel. It comes from the `venues` table when the venue is listed there. Otherwise it comes from an OpenStreetMap address lookup, and only street- or building-level matches are used. Add a venue to the table the first time Harry approves an event there.

## Operator commands

```bash
"$engine" saturday scan --dry-run            # what would be proposed (paid: Tavily + Gemini)
"$engine" saturday scan --apply              # store the candidates for Harry
"$engine" saturday status --date 2026-12-19  # event / fallback / skip / nothing
```

The wrapper loads the legacy provider keys only for `saturday scan`.

## Notes

- **Skip leaves earlier posts alone.** Skip stops new writing only. A post that already exists for the slot stays where it is; cancel it on VENHO OS ("Từ chối – bỏ ngày này").
- **"Từ chối + đổi chủ đề" on an event post.** It frees the slot. A new post is written only from another approved event or after a fallback choice.
- **Posts from before this rule.** Saturday posts approved before this rule (for example 19/12) carry the review warning "Bài Thứ 7 không gắn sự kiện nào đã được duyệt". They are not revoked automatically.
