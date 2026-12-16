.pragma library

// logind's `auto` is the caller's session, or else this user's graphical one:
// the shell may run as a user unit outside any session.
var actions = [
    { id: "lock", icon: "lock", command: ["loginctl", "lock-session", "auto"] },
    { id: "logout", icon: "logout", command: ["loginctl", "terminate-session", "auto"], ask: true },
    { id: "suspend", icon: "bedtime", command: ["systemctl", "suspend"] },
    { id: "reboot", icon: "restart_alt", command: ["systemctl", "reboot"], ask: true },
    { id: "poweroff", icon: "power_settings_new", command: ["systemctl", "poweroff"], ask: true }
];

function find(id) {
    return actions.find(action => action.id === id) ?? actions[0];
}
