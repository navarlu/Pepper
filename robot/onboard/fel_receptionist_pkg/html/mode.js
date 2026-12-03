(function () {
    var memory, session, request = "", busy = false;
    var requestKey = "FEL/LLM/Request", readyKey = "FEL/LLM/Ready";
    function el(id) { return document.getElementById(id); }
    function controls() {
        el("modeA").disabled = el("modeB").disabled = !memory || busy;
        el("end").disabled = !memory || busy;
    }
    function failed() {
        busy = false;
        controls();
        el("error").textContent = "Could not reach Pepper. Please try again.";
    }
    function render(value) {
        request = value || "";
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
    QiSession(function (s) {
        session = s;
        s.service("ALMemory").then(function (m) {
            memory = m;
            memory.getData(requestKey).then(render, failed);
        }, failed);
    }, function () { memory = session = null; failed(); }, location.host);
    setInterval(function () {
        if (!memory || !request) { return; }
        var expected = request;
        memory.getData(readyKey).then(function (value) {
            if (request !== expected) { return; }
            var live = value === expected;
            el("conversation").className = live ? "live" : "";
            el("status").textContent = live ? "Conversation active" : "Starting…";
        }, failed);
    }, 750);
}());
