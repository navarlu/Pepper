session = null
QiSession(connected, disconnected, location.host);

function connected(s) {
    console.log("Session connected");
    session = s;
}

function disconnected(error) {
    console.log("Session disconnected");
}

function launchEventHome(){
    session.service("ALMemory").then(function (memory) {
        memory.raiseEvent("homeEvent", "paramHome");
    });

}
function openSelf(){
        session.service("ALMemory").then(function (memory) {
            memory.raiseEvent("openSelfPresentation", "I'm Pepper");
        });
}

function openChat(){
    session.service("ALMemory").then(function (memory) {
        memory.raiseEvent("openChatBlock", "Chat");
    });
}

function openLab(){
    session.service("ALMemory").then(function (memory) {
        memory.raiseEvent("openLabPresentation", "Lab presentation");
    });
}

function openPerformance(performanceType){
    session.service("ALMemory").then(function (memory) {
        memory.raiseEvent("openPerformance", performanceType);
    });
}

function setLowVolume(){
    session.service("ALMemory").then(function (memory) {
        memory.raiseEvent("setLowVolume", "Low");
    });
}

function setFullVolume(){
    session.service("ALMemory").then(function (memory) {
        memory.raiseEvent("setHighVolume", "High");
    });
}

function shutDown(){
    session.service("ALMemory").then(function (memory) {
        memory.raiseEvent("energyOff", "Goodbye");
    });
}

function setOffVolume(){
    session.service("ALMemory").then(function (memory) {
        memory.raiseEvent("setNoVolume", "No volume");
    });
}

function setCzech(){
    session.service("ALMemory").then(function (memory) {
        memory.raiseEvent("cz", "Czech");
    });
}


function setEnglish(){
    session.service("ALMemory").then(function (memory) {
        memory.raiseEvent("en", "English");
    });
}

function bangChat(){
    session.service("ALMemory").then(function (memory) {
        memory.raiseEvent("openChatBlock", "Bang");
    });
}


function chat_button(){
    session.service("ALMemory").then(function (memory) {
        memory.raiseEvent("openChatBlock", "Chat");
    });
}

function openMenu(){
    session.service("ALMemory").then(function (memory) {
        memory.raiseEvent("openMenu", "Menu");
    });
}

function enableButtons(){
        document.getElementById("presentation").disabled = false;
        document.getElementById("converzation").disabled = false;
        document.getElementById("performance").disabled = false;
      }


