# Sports Lab frontend

This first Next.js slice reads Plays, Combos, and Results from the v1 API. Results includes the summary and pinned pagination.

From this directory, copy `.env.example` to `.env.local`. Set `SPORTS_API_URL` to the verified API origin and `SPORTS_API_TOKEN` to its bearer token. Both variables are server-side. Run `npm ci` and `npm run dev`, then open http://localhost:3000.

Before exposing the frontend outside a trusted environment, configure access control at the frontend host. Visitors to the frontend can see the server-rendered board and results.
