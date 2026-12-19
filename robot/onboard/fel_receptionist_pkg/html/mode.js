(function () {
    var memory, session, request = "", busy = false;
    var requestKey = "FEL/LLM/Request", readyKey = "FEL/LLM/Ready";
    var connection, previousSample, freshUntil = 0, speechState, missingMic, ready;
    var networkUntil = 0, onHotspot, pollNumber = 0, networkPoll = 0;
    var hotspotName = "lucas-wifi";
    function el(id) { return document.getElementById(id); }
    function controls() {
        el("modeA").disabled = el("modeB").disabled = el("modeC").disabled = !memory || busy;
        el("end").disabled = !memory || busy;
    }
    function failed() {
        busy = false;
        controls();
        el("error").textContent = "Could not reach Pepper. Please try again.";
    }
    function render(value) {
        request = value || "";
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
    el("modeA").onclick = function () { select("A"); };
    el("modeB").onclick = function () { select("B"); };
    el("modeC").onclick = function () { select("C"); };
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
        var internal = request.charAt(0) === "C";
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
        else if (missingMic) { message = internal ? "Waiting for Pepper microphones…" : "Connect the USB microphone receiver to the Pi."; }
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
        memory = session = connection = previousSample = null;
        networkUntil = freshUntil = 0;
        indicators();
        failed();
    }, location.host);
    setInterval(checkNetwork, 3500);
    setInterval(checkSpeech, 1000);
}());
