/* Voice agent: speaks the assistant's messages and listens for the reply, using
   the browser's own voice and microphone. The booking logic is the same as in chat.

   Voice.start({ send, stage, onChange, onEnd })
     send(text)  sends what the customer said, resolves to { texts, over }
     stage()     "qualifying", "offering" or "booked"
     onChange    called with (phase, words) to update the screen
     onEnd       called once with a reason to show, or "" */
const Voice = (() => {
  const recognition = () => window.SpeechRecognition || window.webkitSpeechRecognition;
  const messages = {
    "not-allowed": "The microphone is blocked. Allow it in your browser's address bar, then call again.",
    "service-not-allowed": "This browser can't turn speech into text. Open this page in Chrome or Edge.",
    "network": "This browser can't turn speech into text right now. Open this page in Chrome or Edge.",
    "audio-capture": "No microphone was found. Connect one, then call again.",
  };
  let call = null;

  /* Chat text -> what a person would say on the phone. */
  function spoken(text) {
    const time = (_, h, m) => `${h % 12 || 12}${m === "00" ? "" : ` ${m}`} ${h < 12 ? "AM" : "PM"}`;
    return text
      .replace(/ \(made-up address\)/g, "")
      .replace(/^(\d)\. (.+?), (\d\d:\d\d)$/gm, "Option $1: $2 at $3.")
      .replace(/, (\d\d:\d\d)/g, " at $1")
      .replace(/\b(\d\d):(\d\d)\b/g, time)
      .replace(/Reply STOP at any time to end these messages/g, "You can say stop at any time")
      .replace(/Reply 1 or 2/g, "Say 1 or 2")
      .replace(/Reply CHANGE or CANCEL/g, "Say change or cancel")
      .replace(/Just reply here/g, "Just tell me")
      .replace(/reply to you here/g, "get back to you")
      .replace(/\s*\n\s*/g, " ");
  }

  /* Speech recognition often writes "one" or "to" when someone picks option 1 or 2. */
  function heard(text, stage) {
    const words = text.trim();
    if (stage !== "offering") return words;
    if (/^(the )?(option |number )?(one|won|first)( one)?( please)?\W*$/i.test(words)) return "1";
    if (/^(the )?(option |number )?(two|to|too|second)( one)?( please)?\W*$/i.test(words)) return "2";
    return words;
  }

  function sayOne(sentence, c) {
    return new Promise(done => {
      const u = new SpeechSynthesisUtterance(sentence);
      u.lang = "en-US";
      u.voice = speechSynthesis.getVoices().find(v => v.lang.startsWith("en") && /natural|google|samantha|zira/i.test(v.name)) ?? null;
      // Some browsers never report the end, so carry on after a generous wait.
      const timer = setTimeout(done, 3000 + sentence.length * 110);
      u.onend = u.onerror = () => { clearTimeout(timer); done(); };
      c.skip = () => { speechSynthesis.cancel(); clearTimeout(timer); done(); };
      speechSynthesis.speak(u);
    });
  }

  async function speak(text, c) {
    c.skipped = false;
    for (const sentence of spoken(text).split(/(?<=[.?!])\s+/).filter(Boolean)) {
      if (c.over || c.skipped) return;
      c.onChange("speaking", spoken(text));
      await sayOne(sentence, c);
    }
  }

  function listen(c) {
    return new Promise((done, fail) => {
      const r = c.recognition = new (recognition())();
      let final = "", problem = "";
      r.lang = "en-US";
      r.interimResults = true;
      r.onresult = e => {
        let words = "";
        for (const result of e.results) { words += result[0].transcript; if (result.isFinal) final = words; }
        c.onChange("listening", words);
      };
      r.onerror = e => { problem = e.error; };
      r.onend = () => messages[problem] ? fail(Error(messages[problem])) : done(final.trim());
      r.start();
    });
  }

  function end(reason = "") {
    if (!call) return;
    const c = call;
    call = null;
    c.over = true;
    speechSynthesis.cancel();
    c.recognition?.abort();
    c.onEnd(reason);
  }

  async function start(options) {
    if (call) return;
    const c = call = { ...options, over: false };
    if (!recognition() || !window.speechSynthesis) return end(messages["service-not-allowed"]);
    try {
      await speak(options.greeting, c);
      let silent = 0;
      while (!c.over) {
        c.onChange("listening", "");
        const words = await listen(c);
        if (c.over) return;
        if (!words) {
          if (++silent === 2) { await speak("I can't hear you, so I'll end the call. You can carry on in the chat.", c); return end(); }
          await speak("Sorry, I didn't hear anything. Are you still there?", c);
          continue;
        }
        silent = 0;
        c.onChange("thinking", words);
        const answer = await c.send(heard(words, c.stage()));
        if (c.over) return;
        if (!answer) { await speak("Sorry, I lost the connection. Please try again.", c); continue; }
        for (const text of answer.texts) await speak(text, c);
        if (answer.over) return end();
      }
    } catch (error) {
      if (!c.over) end(error.message);
    }
  }

  const skip = () => { if (call?.skip) { call.skipped = true; call.skip(); } };
  return { start, end, skip, spoken, heard, active: () => Boolean(call) };
})();
