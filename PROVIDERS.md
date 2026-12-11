# List your API on RouterGrowth

RouterGrowth sends agents' go-to-market calls (lead lists, emails and phones, company signals, SEO, social, ads, outbound) to the provider that fits each one. If you run an API an agent would call for that work, you can add it yourself with a pull request, or ask us to add it with a "List my API" issue.

## Two ways to be listed

**Your customers' own key.** A workspace pastes the key it already has with you. Its calls run on its own account, at your price, and you keep the customer and the billing. RouterGrowth adds discovery, one schema and the agent surfaces (MCP, CLI, skills).

**Full integration.** RouterGrowth holds an account with you and bills each workspace per call from its prepaid wallet. Every workspace can call you with no signup on your side, and you take a place in the waterfall for the capabilities you serve.

Say which one you want when you submit. You can start with the first and move to the second later.

## The rules

1. **Pay per call.** For a full integration, RouterGrowth pays you for the calls it sends: no subscription, no seat, no monthly minimum.
2. **A better rate than your entry plan.** For a full integration, the rate you give RouterGrowth per call is lower than what your entry plan works out to per call. A workspace should not pay more here than it would by coming to you directly.
3. **A mention.** For either listing, you publish a post about the integration, or add RouterGrowth to a list of tools you already publish, with a link.
4. **A star.** For either listing, your company's GitHub account stars this repository.

## How to submit

There are two doors. Both are public, and both end in the same hand review.

**With an engineer: a pull request.** Fork this repository, add your adapter on a branch, and open a pull request from your fork.

1. Write the adapter and its test. [CONTRIBUTING.md](CONTRIBUTING.md) has the steps under "Add a provider".
2. In the pull request, say which listing you want and which capability area your API serves (enrichment, signals, SEO, social, ads or actions), link your API documentation and your public pricing page, and name the capabilities you ran against your real API.

**Without one: a "List my API" issue.** [Open the form](https://github.com/RouterGrowth/routergrowth/issues/new?template=list-my-api.yml), fill in your docs, pricing page and the calls an agent would make, and we write the adapter. It takes longer than a pull request, because we write the adapters in turn.

Then, either way:

3. For a full integration, send the rate you offer to providers@routergrowth.com with the link to your pull request or issue. Keep it out of GitHub: this repository carries no prices.
4. We review the adapter by hand, deploy it on the hosted service and tell you when it is live. Send us the link to your post and we add it to your provider page. Questions before you start go to the same address.

A listing can be paused when the provider's answers stop matching what the adapter promises, or when a rule above stops being kept.
