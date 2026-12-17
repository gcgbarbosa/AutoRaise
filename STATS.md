# Stats

| metric             | value                                           |
| :----------------- | :---------------------------------------------- |
| window             | 2026-11-10 20:21:03 → 20:47:33 (+01:00), 26m30s |
| requests           | 205 (main agent only, no subagents)             |
| tool calls         | 237                                             |
| input tokens       | 292,429                                         |
| output tokens      | 150,126                                         |
| cache-read tokens  | 30,317,184                                      |
| cache-write tokens | 0                                               |
| total tokens       | 30,759,739                                      |
| cache hit rate     | 99.04%                                          |
| avg output/request | 732                                             |
| unpriced requests  | 0                                               |
| model              | deepseek-v4.1-flash (opencode-go)               |

## Cost

| component  | USD    |
| :--------- | :----- |
| input      | 0.0439 |
| output     | 0.0901 |
| cache read | 0.0910 |
| total      | 0.2249 |

No-cache input estimate $4.5914 → caching saved 97.1% of input cost. Timing: 21m51s summed request time, avg 6.43s/request, avg TTFT 1.64s.

Status-line `token_total` for this session = 442,555 (input+output; 35.6M cache reads excluded).
