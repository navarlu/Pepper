(function () {
    var memory, session, request = "", busy = false;
    var modes = ["A", "B", "C", "D", "E"];
    function usesPepperMic() { return /^[CDE]-/.test(request); }
    var requestKey = "FEL/LLM/Request", readyKey = "FEL/LLM/Ready";
    var connection, previousSample, freshUntil = 0, speechState, missingMic, ready;
    var networkUntil = 0, onHotspot, pollNumber = 0, networkPoll = 0;
    var hotspotName = "lucas-wifi";
    function el(id) { return document.getElementById(id); }
    var detailsKey = "FEL/LLM/DetailsFor", detailsOpen = false, detailsPending = false;
    var detailsPoll = 0, lastPayload = "", lastUpdate = 0;
    function put(id, value) {
        var node = el(id);
        if (node.textContent !== value) {
            node.textContent = value;
            node.scrollTop = 0;
        }
    }
    function ms(value) { return typeof value === "number" ? Math.round(value) + " ms" : "—"; }
    function showDetails(data) {
        put("channel", data.channel || (usesPepperMic() ? "Pepper" : "USB"));
        el("meterFill").style.width = (data.level || 0) + "%";
        put("agentState", data.agent_state || "—");
        put("queue", ms(data.queue_ms));
        put("gap", ms(data.gap));
        put("visitor", data.user || "Waiting for speech…");
        put("reply", data.assistant || "Waiting for a reply…");
        put("userState", data.user_state === "speaking" ? "Speaking" : "");
        put("pepperState", data.agent_state === "speaking" ? "Speaking" : "");
        put("toolList", (data.tools || []).map(function (tool) {
            return tool.name + (tool.gesture ? " · " + tool.gesture : "") + "  —  " +
                tool.status + (typeof tool.ms === "number" ? "  ·  " + ms(tool.ms) : "");
        }).join("\n") || "No tools called yet");
        put("detailsFoot", !data.session ? "Waiting for live details…" :
            "Echo cancellation " + (typeof data.aec !== "boolean" ? "—" : data.aec ? "on" : "off") +
            "   ·   Mic drops " + (typeof data.dropped_blocks_total === "number" ? data.dropped_blocks_total : "—") +
            (usesPepperMic() ? "   ·   Speaker underruns " + data.underruns : ""));
    }
    function panel(open) {
        detailsOpen = open;
        detailsPoll += 1;
        detailsPending = false;
        lastPayload = "";
        lastUpdate = 0;
        el("main").className = open ? "inspect" : "";
        el("details").hidden = !open;
        el("activity").hidden = !open;
        el("detailsToggle").setAttribute("aria-pressed", String(open));
        put("detailsToggle", open ? "Hide details" : "Live details");
        showDetails({});
    }
    function checkDetails() {
        if (!detailsOpen || !memory || !request) { return; }
        if (lastUpdate && (Date.now() - lastUpdate > 2500 || (freshUntil && freshUntil <= Date.now()))) {
            showDetails({});
            lastPayload = "";
            lastUpdate = 0;
        }
        if (detailsPending || (freshUntil && freshUntil <= Date.now())) { return; }
        var probe = detailsPoll;
        detailsPending = true;
        memory.getData("FEL/LLM/Details").then(function (value) {
            if (probe !== detailsPoll) { return; }
            detailsPending = false;
            if (!value) { return; }
            if (value !== lastPayload) {
                var data;
                try { data = JSON.parse(value); } catch (e) { return; }
                if (!data || data.session !== request) { return; }
                showDetails(data);
                lastPayload = value;
            }
            lastUpdate = Date.now();
        }, function () { if (probe === detailsPoll) { detailsPending = false; } });
    }
    el("detailsToggle").onclick = function () {
        if (!memory || !request || busy) { return; }
        panel(!detailsOpen);
        var probe = detailsPoll;
        memory.insertData(detailsKey, detailsOpen ? request : "").then(checkDetails, function () {
            if (probe === detailsPoll) {
                panel(false);
                put("error", "Live details unavailable. Please try again.");
            }
        });
    };
    function controls() {
        modes.forEach(function (mode) { el("mode" + mode).disabled = !memory || busy; });
        el("end").disabled = !memory || busy;
    }
    function failed() {
        busy = false;
        controls();
        el("error").textContent = "Could not reach Pepper. Please try again.";
    }
    function render(value) {
        request = value || "";
        panel(false);
        // A page reload can restore an active conversation, but diagnostics
        // should always require a fresh tap.
        memory.insertData(detailsKey, "").then(function () {}, function () {
            console.warn("Could not clear the tablet details request");
        });
        ready = "";
        el("picker").hidden = !!request;
        el("conversation").hidden = !request;
        el("conversation").className = "";
        el("mode").textContent = request ? "Mode " + request.charAt(0) : "";
        el("status").textContent = "Starting…";
        el("error").textContent = "";
        busy = false;
        controls();
    }
    function select(mode) {
        if (!memory || busy) { return; }
        busy = true;
        controls();
        // A fresh ID distinguishes consecutive conversations in the same mode.
        var value = mode ? mode + "-" + Date.now() + "-" + Math.floor(Math.random()*1000000) : "";
        memory.insertData(requestKey, value).then(function () { render(value); }, failed);
    }
    modes.forEach(function (mode) {
        el("mode" + mode).onclick = function () { select(mode); };
    });
    el("end").onclick = function () { select(""); };
    el("home").onclick = function () {
        if (session) { session.service("ALAutonomousLife").then(function (life) {
            return life.switchFocus("demo_czc-10cb16/behavior_1");
        }).then(null, failed); }
    };
    Array.prototype.forEach.call(document.querySelectorAll("[data-volume]"), function (button) {
        button.onclick = function () {
            if (session) { session.service("ALAudioDevice").then(function (audio) {
                return audio.setOutputVolume(Number(button.getAttribute("data-volume")));
            }).then(null, failed); }
        };
    });
    function indicator(id, label, tone) {
        var node = el(id);
        if (node.textContent !== label) { node.textContent = label; }
        node.className = tone;
    }
    function indicators() {
        var wifi = networkUntil > Date.now() ? (onHotspot ? "Connected" : "Disconnected") : "Unknown";
        indicator("hotspot", wifi, wifi === "Connected" ? "good" : wifi === "Disconnected" ? "warning" : "");
        var state = freshUntil > Date.now() ? speechState : "unknown";
        var labels = {running: "Running", idle: "Idle", partial: "Partially running",
                      unavailable: "Unavailable", unknown: "Awaiting Pi"};
        indicator("speech", labels[state], state === "running" ? "good" :
                  state === "partial" || state === "unavailable" ? "warning" : "");
        var internal = usesPepperMic();
        if (freshUntil <= Date.now() || typeof missingMic !== "boolean") {
            indicator("mic", "Awaiting Pi", "");
        } else {
            indicator("mic", internal ? (missingMic ? "Connecting" : "Pepper") : (missingMic ? "Missing" : "USB"), missingMic ? "warning" : "good");
        }
        if (!request) { return; }
        var live = state === "running" && !missingMic && ready === request;
        el("conversation").className = live ? "live" : "";
        var message = "Starting…";
        if (state === "unknown") { message = "Waiting for the Pi controller…"; }
        else if (state === "unavailable") { message = "Cannot reach Docker on the Pi."; }
        else if (missingMic) { message = internal ? "Connecting Pepper audio…" : "Connect the USB microphone receiver to the Pi."; }
        else if (live) { message = "Conversation active"; }
        el("status").textContent = message;
    }
    function checkNetwork() {
        if (!connection) { return; }
        var probe = ++networkPoll;
        connection.services().then(function (services) {
            if (probe !== networkPoll || !connection) { return; }
            onHotspot = services.some(function (pairs) {
                var fields = {};
                pairs.forEach(function (pair) { fields[pair[0]] = pair[1]; });
                return fields.Name === hotspotName && (fields.State === "ready" || fields.State === "online");
            });
            networkUntil = Date.now() + 9000;
            indicators();
        }, function () { /* Last successful reading expires automatically. */ });
    }
    function checkSpeech() {
        indicators();
        if (!memory) { return; }
        var probe = ++pollNumber, expected = request;
        memory.getListData(["FEL/LLM/SpeechStatus", readyKey]).then(function (values) {
            if (probe !== pollNumber || !memory || !values[0]) { return; }
            var sample = JSON.parse(values[0]);
            // Observe a changing heartbeat. Pepper and the tablet have independent clocks.
            if (previousSample && previousSample !== values[0]) {
                freshUntil = Date.now() + 9000;
            }
            previousSample = values[0];
            speechState = sample[1];
            missingMic = sample[2];
            if (expected === request) { ready = values[1]; }
            indicators();
        }, function () { /* A stopped controller cannot refresh the heartbeat. */ });
    }
    QiSession(function (s) {
        session = s;
        s.service("ALConnectionManager").then(function (manager) {
            connection = manager;
            checkNetwork();
        }, function () { networkUntil = 0; indicators(); });
        s.service("ALMemory").then(function (m) {
            memory = m;
            memory.getData(requestKey).then(render, failed);
            checkSpeech();
        }, failed);
    }, function () {
        panel(false);
        memory = session = connection = previousSample = null;
        networkUntil = freshUntil = 0;
        indicators();
        failed();
    }, location.host);
    setInterval(checkNetwork, 3500);
    setInterval(checkSpeech, 1000);
    setInterval(checkDetails, 400);
}());
