pragma ComponentBehavior: Bound

import QtQuick
import Quickshell
import qs.widgetapi
import "actions.js" as Actions

// Lock or suspend on click; every session action in the menu. Log Out, Restart
// and Shut Down ask first.
ActionWidget {
    id: root

    readonly property var labels: ({
        lock: qsTr("Lock"),
        logout: qsTr("Log Out"),
        suspend: qsTr("Suspend"),
        reboot: qsTr("Restart"),
        poweroff: qsTr("Shut Down")
    })
    readonly property var questions: ({
        logout: qsTr("Log out?"),
        reboot: qsTr("Restart?"),
        poweroff: qsTr("Shut down?")
    })
    readonly property var click: Actions.saved(root.widgetData.click)
    // The action waiting on the person's answer.
    property var asked: null

    name: root.labels[root.click.id]
    icon: root.click.icon
    entries: Actions.actions.map(action => ({ id: action.id, text: root.labels[action.id], icon: action.icon }))

    function run(action: var): void {
        if (!action.ask) {
            Quickshell.execDetached(action.command);
            return;
        }
        root.asked = action;
        root.confirm(root.questions[action.id], qsTr("Open apps will close, and unsaved work may be lost."),
                     root.labels[action.id]);
    }

    onActivated: root.run(root.click)
    onPicked: id => {
        const action = Actions.find(id);
        if (action)
            root.run(action);
    }
    onConfirmed: {
        if (root.asked)
            Quickshell.execDetached(root.asked.command);
        root.asked = null;
    }
}
