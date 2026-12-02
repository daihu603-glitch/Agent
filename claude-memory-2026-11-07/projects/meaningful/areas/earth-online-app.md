---
name: "earth-online-app"
description: "地球Online — 用户自己开发的手机端APP（人生任务/打卡/经验值/成长曲线），已迭代到第12代，正在考虑加新功能"
---

- plans to build their own mobile app "地球Online" (人生任务栏): main quests, side quests, check-in/complete, XP, character growth curve, daily reminder
- chose mobile app (手机端) over mini program
- wants a feature list, page structure and development roadmap for it
- has already finished the design and iterated to version 12 (第12代); wants to add more practical features
- the app's main focus is emotional (情感方面); wants emotion-related features added
- current version is 1.11.0 (Android, as of 2026-10-24), 9 feature modules: tasks/habits, growth & achievements (five dims: 体力/财力/技能/情感/探索), 森屿 AI chat (小智 or personal OpenAI-compatible API), 情绪形象, 声音复刻/朗读, 人生主线/森屿小屋, 作品手记/人生档案/时间胶囊, 心语电台/足迹地图/回忆信箱, 时光记录/设置/备份; data is local-only, no auto cloud sync; wants more practical and emotional features
- now at version 1.12.2 (versionCode 19, 2026-10-29), Android WebView app (JS front end + Java shell, source at D:\Online\EarthOnline, 91 Node tests + 45 Java tests); newly added since 1.11.0: 专注番茄钟, 周报/月报/每周成长信, 记账本, 书影音, 心情签到, 每天一问, 照片回廊, 模板工坊, 生活副本; still manual ZIP backup only, no cloud sync, no app lock mentioned; asked what to add/improve
- user's own account has reached level 299 and the 段位 no longer changes; wants more gentle/healing-style 段位 names beyond the current ones, to hand to GPT to implement (2026-10-29)
- GPT implemented 1.12.3 (versionCode 20, 2026-10-29): achievement XP cap 100, countdown notifications, custom 心语库, global search, 90-day insights, weekly focus loop, 去年今天, 重要的人 profiles with reminders, 主线 deadline estimate, 13 ranks from level 300 (初见暖阳…归于温柔); user asked what in it needs improving
