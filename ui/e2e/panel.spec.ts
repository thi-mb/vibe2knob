import { expect, test, type Page } from "@playwright/test";

// Journeys from the mocks, run against the fake hub. Each test saves a screenshot per
// theme to e2e/screenshots/, which CI uploads for review.

async function shoot(page: Page, name: string) {
  for (const scheme of ["dark", "light"] as const) {
    await page.emulateMedia({ colorScheme: scheme });
    await page.screenshot({ path: `e2e/screenshots/${name}-${scheme}.png` });
  }
  await page.emulateMedia({ colorScheme: "dark" });
}

async function open(page: Page, scenario: string, setupDone = true) {
  await page.addInitScript((done) => {
    if (done) localStorage.setItem("vibe2knob.setupDone", "true");
  }, setupDone);
  await page.goto(`/?fake=${scenario}`);
}

test("ask a vibe: steps stream in with knobs and a Listen prompt", async ({ page }) => {
  await open(page, "empty");
  await expect(page.getByText("What should it feel like?")).toBeVisible();
  await expect(page.getByRole("button", { name: /Warm Pad, following your selection/ })).toBeVisible();
  await shoot(page, "01-empty");

  await page.getByLabel("Describe the vibe").fill("make it wider");
  await page.getByRole("button", { name: "Send" }).click();
  await expect(page.locator(".user-msg")).toHaveText("make it wider");
  await expect(page.getByRole("listitem").filter({ hasText: "Chorus-Ensemble" })).toBeVisible();
  await expect(page.getByText("Listen", { exact: true })).toBeVisible();
  await expect(page.getByRole("button", { name: "Pad width", exact: true })).toBeVisible(); // topic title
  await page.getByRole("button", { name: /Step 1: Utility › Width\. Mark done/ }).click();
  await expect(page.getByRole("button", { name: /Step 1: Utility › Width\. Done/ })).toBeVisible();
  await shoot(page, "02-ask");
});

test("saved chats reload their history and switch by tab", async ({ page }) => {
  await open(page, "chat");
  await expect(page.getByText("Spread the pad around")).toBeVisible();
  await page.getByRole("button", { name: "Low-end mud", exact: true }).click();
  await expect(page.getByText("Three things fight under 200 Hz")).toBeVisible();
  await expect(page.locator(".step-track").first()).toContainText("Warm Pad");
  await shoot(page, "03-multi-track");
});

test("refine with a quick reply", async ({ page }) => {
  await open(page, "chat");
  await page.getByRole("button", { name: "too much" }).click();
  await expect(page.getByText("The wash comes from the chorus")).toBeVisible();
  await expect(page.getByText("0.5–1 Hz")).toBeVisible();
  await shoot(page, "04-refine");
});

test("@ pins a track and the picker lists the chain", async ({ page }) => {
  await open(page, "chat");
  await page.getByRole("button", { name: "@ Add track" }).click();
  await expect(page.getByRole("option", { name: /Lead Vox/ })).toContainText("EQ Eight → Compressor → Reverb");
  await shoot(page, "05-picker");
  await page.getByRole("option", { name: /Lead Vox/ }).click();
  await page.keyboard.press("Escape");
  await expect(page.getByRole("button", { name: "Remove Lead Vox" })).toBeVisible();
  await expect(page.getByText(/Following Warm Pad · 1 pinned/)).toBeVisible();
});

test("selection changes in Live move the follow chip", async ({ page }) => {
  await open(page, "chat");
  await expect(page.getByRole("button", { name: /Warm Pad, following/ })).toBeVisible();
  await page.evaluate(() => window.__fakeHub!.select(1));
  await expect(page.getByRole("button", { name: /Sub Bass, following/ })).toBeVisible();
});

test("a general chat has no tracks", async ({ page }) => {
  await open(page, "empty");
  await page.getByRole("button", { name: /following your selection in Live/ }).click();
  await expect(page.getByText("General · no tracks")).toBeVisible();
  await page.getByLabel("Describe the vibe").fill("Guitar Rig doesn't show up in Live");
  await page.keyboard.press("Enter");
  await expect(page.getByText("only lists plugins from the formats")).toBeVisible();
  // The answer's markdown renders, and no raw markers show.
  await expect(page.locator(".prose ol li")).toHaveCount(2);
  await expect(page.locator(".prose strong").last()).toHaveText("Rescan");
  await expect(page.locator(".prose code")).toHaveText("Option");
  await expect(page.locator(".prose")).not.toContainText("**");
  await expect(page.locator(".step")).toHaveCount(0);
  await shoot(page, "06-general");
});

test("Live offline offers example tracks", async ({ page }) => {
  await open(page, "offline");
  await expect(page.getByText("I can't hear your session yet")).toBeVisible();
  await expect(page.getByLabel("Describe the vibe")).toBeDisabled();
  await shoot(page, "07-offline");
  await page.getByRole("button", { name: "Sub Bass" }).first().click();
  await expect(page.getByRole("button", { name: /Sub Bass, following/ })).toBeVisible();
  await expect(page.getByLabel("Describe the vibe")).toBeEnabled();
});

test("a progress line shows what the turn is on until the answer lands", async ({ page }) => {
  await open(page, "empty");
  const release = () => page.evaluate(() => window.__fakeHub!.release());
  const progress = page.locator(".progress");
  await page.evaluate(() => window.__fakeHub!.hold(["reading", "thinking", "steps"]));
  await page.getByLabel("Describe the vibe").fill("make it wider");
  await page.keyboard.press("Enter");
  await expect(progress).toContainText("READING THE SESSION");
  await expect(page.getByRole("button", { name: "Send" })).toBeDisabled();
  await shoot(page, "16-progress-reading");

  await release();
  await expect(progress).toContainText("THINKING");
  await expect(progress).toContainText("· 2s"); // the timer counts from the send
  await shoot(page, "17-progress-thinking");

  await release();
  await expect(progress).toContainText("WRITING STEPS");
  await expect(page.locator(".prose")).toContainText("Chorus-Ensemble");
  await expect(page.locator(".cursor")).toHaveCount(0);
  await shoot(page, "18-progress-steps");

  await page.evaluate(() => window.__fakeHub!.release(true));
  await expect(page.getByRole("listitem").filter({ hasText: "Chorus-Ensemble" })).toBeVisible();
  await expect(progress).toHaveCount(0);
});

test("a failed turn shows its error inside the chat", async ({ page }) => {
  await open(page, "empty");
  await page.getByLabel("Describe the vibe").fill("this will fail");
  await page.keyboard.press("Enter");
  await expect(page.getByRole("alert")).toContainText("didn't answer");
});

test("first run walks through the three steps", async ({ page }) => {
  await open(page, "firstrun", false);
  await expect(page.getByText("Tell it the vibe. You turn the knobs.")).toBeVisible();
  await shoot(page, "00-setup");
  await page.getByLabel("Anthropic API key").fill("sk-ant-test");
  await page.getByRole("button", { name: "Connect" }).click();
  await expect(page.getByRole("button", { name: "Start" })).toBeVisible();
  await page.getByRole("button", { name: "Start" }).click();
  await expect(page.getByText("What should it feel like?")).toBeVisible();
});

test("settings show the key state, never the key", async ({ page }) => {
  await open(page, "chat");
  await page.getByRole("button", { name: "Settings" }).click();
  await expect(page.getByLabel("Anthropic API key")).toHaveValue("");
  await expect(page.getByLabel("Anthropic API key")).toHaveAttribute("placeholder", /Saved/);
  await page.getByRole("button", { name: "Test" }).click();
  await expect(page.getByText("Key works")).toBeVisible();
  await shoot(page, "08-settings");
  await page.getByRole("button", { name: "Back to chats" }).click();
  await expect(page.getByText("Spread the pad around")).toBeVisible();
});

test("a hub restart reconnects and reloads the chat", async ({ page }) => {
  await open(page, "chat");
  await expect(page.getByText("Spread the pad around")).toBeVisible();
  await page.evaluate(() => window.__fakeHub!.drop());
  await expect(page.getByText("Spread the pad around")).toBeVisible();
  await expect(page.locator(".status").first()).toContainText("Live");
});

test("the panel fills a wide window and moves tabs into a sidebar", async ({ page }) => {
  await open(page, "chat");
  const tabs = page.getByRole("navigation", { name: "Chats" });
  const isSidebar = async () => {
    const box = (await tabs.boundingBox())!;
    return box.height > box.width;
  };

  await page.setViewportSize({ width: 800, height: 860 });
  await expect(page.getByText("Spread the pad around")).toBeVisible();
  expect(await isSidebar()).toBe(false);
  await shoot(page, "11-medium");

  await page.setViewportSize({ width: 1400, height: 860 });
  await expect.poll(isSidebar).toBe(true);
  await expect(page.getByRole("button", { name: "New chat" })).toContainText("New chat");
  const composer = (await page.locator(".composer .input-row").boundingBox())!;
  expect(composer.width).toBeLessThanOrEqual(760); // a readable column, not the full width
  await page.getByRole("button", { name: "Low-end mud", exact: true }).click();
  await expect(page.getByText("Three things fight under 200 Hz")).toBeVisible();
  await shoot(page, "12-wide");
});

test("a chat shows what it used: header total, breakdown and a footer per answer", async ({ page }) => {
  await open(page, "chat");
  await expect(page.getByText("Spread the pad around")).toBeVisible();
  const total = page.locator(".usage-total");
  await expect(total).toHaveText(/^\d+(\.\d)?k tokens · (~\$|<\$)/);
  await expect(page.getByRole("meter", { name: "Context used" })).toBeVisible();
  await page.locator(".assistant-turn").first().hover();
  await expect(page.locator(".turn-usage").first()).toHaveText(/in · .* out · .* · Haiku 5\.5/);
  await total.click();
  const pop = page.getByRole("dialog", { name: "This chat's usage" });
  const sent = pop.getByRole("button", { name: /Sent to the model/ });
  await expect(sent).toHaveAttribute("aria-expanded", "false"); // the lists start folded
  await expect(pop).not.toContainText("Instructions");
  await shoot(page, "13-chat-usage");
  await sent.click();
  await expect(pop).toContainText("Instructions");
  await expect(pop).toContainText("~"); // estimated parts are marked
  // Hovering a part of the bar names it and highlights its row.
  await pop.locator(".part-seg.in").first().hover();
  await expect(pop.locator(".part-tip")).toContainText("Instructions");
  await expect(pop.locator(".usage-part.active")).toContainText("Instructions");
  await shoot(page, "13b-chat-usage-open");
  await page.keyboard.press("Escape");
  await expect(pop).toHaveCount(0);
  // A new answer adds to the total.
  const before = await total.textContent();
  await page.getByRole("button", { name: "too much" }).click();
  await expect(page.getByText("The wash comes from the chorus")).toBeVisible();
  await expect(total).not.toHaveText(before!);
  await total.click();
  await expect(pop.getByRole("button", { name: /Sent to the model/ })).toContainText("2 calls");
});

test("a long chat suggests starting a new one", async ({ page }) => {
  await open(page, "long");
  await expect(page.getByText(/Long chat: each new message resends about 1\d\dk tokens/)).toBeVisible();
  await shoot(page, "14-long-chat");
  await page.getByRole("status").filter({ hasText: "Long chat" }).getByRole("button", { name: "New chat" }).click();
  await expect(page.getByText("What should it feel like?")).toBeVisible();
});

test("Settings › Usage shows totals, a daily chart and the chats that cost most", async ({ page }) => {
  await open(page, "chat");
  await page.getByRole("button", { name: "Settings" }).click();
  const usage = page.getByRole("region", { name: "Usage" });
  await expect(usage.getByRole("button", { name: "30 days" })).toHaveAttribute("aria-pressed", "true");
  await expect(usage.getByRole("img", { name: /Tokens per day/ })).toBeVisible();
  await expect(usage.getByText("prompt from cache")).toBeVisible();
  await expect(usage.getByRole("table", { name: "By model" })).toContainText("Haiku 5.5");
  await expect(usage.getByRole("table", { name: "By kind" })).toContainText("Chat titles");
  await expect(usage).toContainText("Costs are estimates from prices checked on 2026-10-22");
  await usage.scrollIntoViewIfNeeded();
  await shoot(page, "15-settings-usage");
  // Hovering a day shows its total.
  await usage.locator(".bar-hit").last().hover();
  await expect(usage.locator(".chart-tip")).toContainText(/tokens/);
  // Scrolling Settings to the end never scrolls the page itself.
  await page.locator(".settings").evaluate((el) => el.scrollTo(0, el.scrollHeight));
  await page.mouse.wheel(0, 2000);
  expect(await page.evaluate(() => document.scrollingElement!.scrollHeight - innerHeight)).toBeLessThanOrEqual(0);
  await usage.getByRole("button", { name: "Today" }).click();
  await expect(usage.getByRole("img", { name: /Tokens per day/ })).toHaveCount(0); // one day: no chart
  const chats = usage.getByRole("table", { name: "Chats" });
  await expect(chats).toContainText("Low-end mud");
  await chats.getByRole("button", { name: "Pad width" }).click();
  await expect(page.getByText("Spread the pad around")).toBeVisible();
});

test("a low-end ask reads tracks: the progress line names them and the chips pin them", async ({ page }) => {
  await open(page, "chat");
  await page.getByRole("button", { name: "Low-end mud", exact: true }).click();
  // On replay: Sub Bass was read and can be pinned; Warm Pad is followed, so it's in already.
  const replayed = page.locator(".assistant-turn").first().getByRole("group", { name: "Looked at" });
  await expect(replayed.getByRole("button", { name: "Pin Sub Bass to this chat" })).toBeVisible();
  await expect(replayed.getByRole("button", { name: "Warm Pad is in this chat" })).toBeDisabled();

  await page.evaluate(() => window.__fakeHub!.hold(["looked"]));
  await page.getByLabel("Describe the vibe").fill("the low end is still muddy");
  await page.keyboard.press("Enter");
  const progress = page.locator(".progress");
  await expect(progress).toContainText("Reading Beat, Sub Bass");
  const live = page.locator(".assistant-turn").last().getByRole("group", { name: "Looked at" });
  await expect(live.getByRole("button", { name: "Beat is in this chat" })).toBeDisabled(); // pinned
  await expect(live.getByRole("button", { name: "Pin Sub Bass to this chat" })).toBeVisible();
  await shoot(page, "19-reading-tracks");

  await page.evaluate(() => window.__fakeHub!.release(true));
  await expect(page.locator(".assistant-turn").last()).toContainText("Three things fight under 200 Hz");
  await expect(progress).toHaveCount(0);
  await live.getByRole("button", { name: "Pin Sub Bass to this chat" }).click();
  await expect(page.getByRole("button", { name: "Remove Sub Bass" })).toBeVisible();
  await expect(live.getByRole("button", { name: "Sub Bass is in this chat" })).toBeDisabled();
  await shoot(page, "20-looked-at");
});

test("a monthly limit warns once when an answer passes it", async ({ page }) => {
  await open(page, "budget");
  await expect(page.getByText("Spread the pad around")).toBeVisible();
  const banner = page.locator(".budget-banner");
  await expect(banner).toHaveCount(0);

  await page.getByRole("button", { name: "too much" }).click();
  await expect(page.getByText("The wash comes from the chorus")).toBeVisible();
  await expect(banner).toContainText("passed your $5.00 limit");
  await expect(banner).toContainText("Answers keep working");
  await shoot(page, "21-budget-banner");

  await banner.getByRole("button", { name: "Dismiss for this month" }).click();
  await expect(banner).toHaveCount(0);
  // A reload starts the fake hub afresh, just under the limit. Passing it again this month
  // shows no banner: it was dismissed for the month.
  await page.reload();
  await page.getByRole("button", { name: "too much" }).click();
  await expect(page.getByText("The wash comes from the chorus")).toBeVisible();
  await expect.poll(() => page.evaluate(() => document.querySelectorAll(".turn-usage").length)).toBeGreaterThan(1);
  await expect(banner).toHaveCount(0);

  await page.getByRole("button", { name: "Settings" }).click();
  const limit = page.getByLabel("Monthly limit (USD)");
  await expect(limit).toHaveValue("5");
  const usage = page.getByRole("region", { name: "Usage" });
  await expect(usage).toContainText("of $5.00 this month");
  await usage.scrollIntoViewIfNeeded();
  await shoot(page, "22-settings-budget");
  await limit.fill("20");
  await usage.getByRole("button", { name: "Save" }).click();
  await expect(usage).toContainText("of $20.00 this month");
  await limit.fill("");
  await usage.getByRole("button", { name: "Turn off" }).click();
  await expect(usage).not.toContainText("of $20.00");
  await expect(limit).toHaveAttribute("placeholder", "Off");
});

test("Do mode proposes actions that confirm, skip, and undo", async ({ page }) => {
  await open(page, "empty");
  const modeGroup = page.getByRole("group", { name: "Chat mode" });
  await expect(modeGroup.getByRole("button", { name: "Teach" })).toHaveAttribute("aria-pressed", "true");
  await modeGroup.getByRole("button", { name: "Do" }).click();
  await expect(modeGroup.getByRole("button", { name: "Do" })).toHaveAttribute("aria-pressed", "true");
  await expect(page.getByText("What should I change?")).toBeVisible();

  await page.getByLabel("Describe the vibe").fill("solo Beat and pull Sub Bass down 3 dB");
  await page.keyboard.press("Enter");
  const actions = page.getByRole("region", { name: "Actions" });
  await expect(actions).toContainText("Beat");
  await expect(actions).toContainText("Sub Bass");
  await expect(actions.getByRole("button", { name: "Apply all (2)" })).toBeVisible();
  await shoot(page, "23-do-proposed");

  await actions.getByRole("button", { name: "Apply Beat Solo" }).click();
  await expect(actions.locator(".action-card.status-applied")).toHaveCount(1);
  await actions.getByRole("button", { name: "Skip Sub Bass Volume" }).click();
  await expect(actions.locator(".action-card.status-skipped")).toHaveCount(1);
  await shoot(page, "24-do-applied");

  await actions.getByRole("button", { name: "Undo Beat Solo" }).click();
  await expect(actions.locator(".action-card.status-undone")).toHaveCount(1);
});

test("Teach step cards can apply an on-track change and undo it", async ({ page }) => {
  await open(page, "chat");
  await expect(page.getByText("Spread the pad around")).toBeVisible();
  // On-track step has APPLY; add_device step does not.
  await expect(page.getByRole("button", { name: /Apply step 1: Utility/ })).toBeVisible();
  await expect(page.getByRole("button", { name: /Apply step 3:/ })).toHaveCount(0);

  const apply = page.getByRole("button", { name: /Apply step 1: Utility/ });
  await page.evaluate(() => {
    const hub = window.__fakeHub!;
    const receive = hub.receive.bind(hub);
    hub.receive = (socket, message) => {
      if (message.type === "step.apply") {
        hub.receive = receive;
        socket.deliver({
          v: 1, type: "error", request_id: message.request_id ?? null, code: "live",
          message: "Live is temporarily unavailable.", chat_id: null, turn_id: null,
        });
      } else receive(socket, message);
    };
  });
  await apply.click();
  await expect(page.getByText("Live is temporarily unavailable.")).toBeVisible();
  await expect(apply).toBeEnabled();
  await expect(apply).toHaveText("APPLY");
  await apply.click();
  const actions = page.getByRole("region", { name: "Actions" });
  await expect(actions).toContainText("APPLIED");
  await expect(apply).toHaveText("APPLIED");
  await expect(apply).toBeDisabled();
  await actions.getByRole("button", { name: /Undo Warm Pad Utility/ }).click();
  await expect(actions).toContainText("UNDONE");
  await expect(apply).toBeEnabled();
});

test("Settings › Do mode configures default mode and auto-apply, and Voice shows status", async ({ page }) => {
  await open(page, "chat");
  await page.getByRole("button", { name: "Settings" }).click();
  await expect(page.getByText(/Local speech-to-text ready/)).toBeVisible();
  const autoGroup = page.getByRole("group", { name: "Auto-apply actions" });
  const soloBox = autoGroup.getByLabel("Solo");
  await expect(soloBox).not.toBeChecked();
  await soloBox.click();
  await expect(soloBox).toBeChecked();
  await page.getByRole("group", { name: "Default chat mode" }).getByRole("button", { name: "Do" }).click();
  await shoot(page, "25-settings-do-voice");
});

test("speech input records and puts the transcript in the composer without auto-sending", async ({ page }) => {
  await page.addInitScript(() => {
    const fakeTrack = { stop() {} };
    const fakeStream = { getTracks: () => [fakeTrack] } as unknown as MediaStream;
    Object.defineProperty(navigator, "mediaDevices", {
      value: { getUserMedia: async () => fakeStream },
      configurable: true,
    });
    class FakeMediaRecorder {
      static isTypeSupported = () => true;
      state = "inactive";
      mimeType = "audio/webm";
      ondataavailable: ((e: { data: Blob }) => void) | null = null;
      onstop: (() => void) | null = null;
      onerror: (() => void) | null = null;
      start() {
        this.state = "recording";
      }
      stop() {
        this.state = "inactive";
        this.ondataavailable?.({ data: new Blob(["fake-audio"], { type: "audio/webm" }) });
        this.onstop?.();
      }
    }
    (window as unknown as { MediaRecorder: unknown }).MediaRecorder = FakeMediaRecorder;
  });
  await open(page, "empty");
  await page.getByRole("button", { name: "Speak" }).click();
  await expect(page.locator(".recording-bar")).toContainText("RECORDING");
  await page.getByRole("button", { name: "Stop recording" }).click();
  await expect(page.getByLabel("Describe the vibe")).toHaveValue("solo Beat and pull Sub Bass down 3 dB");
  // Never auto-sends: still zero user messages.
  await expect(page.locator(".user-msg")).toHaveCount(0);
});
