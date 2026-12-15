import QtQuick
import QtQuick.Controls.Basic
import QtQuick.Layouts
import QtMultimedia

Rectangle {
    id: stage
    color: "black"
    focus: true
    property bool ready: false
    property bool videoMode: false
    property string note: "正在確認 HDR 輸出…"
    property url photoSource: ""
    property real zoom: 1
    property real photoPanX: 0
    property real photoPanY: 0
    onPhotoSourceChanged: { zoom = 1; photoPanX = 0; photoPanY = 0 }

    component DarkButton: Button {
        id: buttonControl
        implicitHeight: 34
        font.family: "Microsoft JhengHei UI"
        font.pixelSize: 14
        palette.button: "#1a1d21"
        palette.buttonText: "#d4d7dc"
        palette.highlight: "#38bdf8"
        background: Rectangle {
            radius: 5
            color: buttonControl.down ? "#183449" : buttonControl.hovered ? "#252b33" : "#1a1d21"
            border.color: buttonControl.activeFocus ? "#38bdf8" : "#323842"
        }
    }
    component DarkSlider: Slider {
        id: sliderControl
        implicitHeight: 24
        background: Rectangle {
            x: sliderControl.leftPadding
            y: sliderControl.topPadding + sliderControl.availableHeight / 2 - height / 2
            width: sliderControl.availableWidth
            height: 4
            radius: 2
            color: "#323842"
            Rectangle { width: sliderControl.visualPosition * parent.width; height: parent.height; radius: 2; color: sliderControl.enabled ? "#38bdf8" : "#596270" }
        }
        handle: Rectangle {
            x: sliderControl.leftPadding + sliderControl.visualPosition * (sliderControl.availableWidth - width)
            y: sliderControl.topPadding + sliderControl.availableHeight / 2 - height / 2
            width: 14; height: 14; radius: 7
            color: sliderControl.enabled ? "#d4d7dc" : "#596270"
            border.width: sliderControl.activeFocus ? 2 : 0
            border.color: "#38bdf8"
        }
    }
    function timeText(milliseconds) {
        let total = Math.max(0, Math.floor(milliseconds / 1000))
        let minutes = Math.floor(total / 60)
        let seconds = String(total % 60).padStart(2, "0")
        return minutes >= 60 ? Math.floor(minutes / 60) + ":" + String(minutes % 60).padStart(2, "0") + ":" + seconds : String(minutes).padStart(2, "0") + ":" + seconds
    }
    function toggleFullscreen() {
        if (stage.Window.window.visibility === Window.FullScreen) stage.Window.window.showNormal()
        else stage.Window.window.showFullScreen()
    }

    Image {
        anchors.fill: parent
        anchors.bottomMargin: footer.height
        source: stage.photoSource
        fillMode: Image.PreserveAspectFit
        visible: stage.ready && !stage.videoMode
        asynchronous: false
        cache: false
        smooth: true
        scale: stage.zoom
        transform: Translate { x: stage.photoPanX; y: stage.photoPanY }
    }
    VideoOutput {
        id: video
        anchors.fill: parent
        anchors.bottomMargin: footer.height
        visible: stage.ready && stage.videoMode
        fillMode: VideoOutput.PreserveAspectFit
    }
    MediaPlayer {
        id: player
        objectName: "hdrPlayer"
        audioOutput: AudioOutput { id: audio; volume: 0.5 }
        videoOutput: video
    }
    function togglePlay() {
        if (player.playbackState === MediaPlayer.PlayingState) player.pause()
        else player.play()
    }
    function jump(delta) {
        if (player.seekable) player.position = Math.max(0, Math.min(player.duration, player.position + delta))
    }
    Shortcut { sequence: "Space"; enabled: stage.videoMode && stage.ready; onActivated: stage.togglePlay() }
    Shortcut { sequence: "F11"; onActivated: stage.toggleFullscreen() }
    Keys.onPressed: function(event) {
        if (event.key === Qt.Key_Escape) stage.Window.window.close()
        else if (event.key === Qt.Key_Left && stage.videoMode) jump(-5000)
        else if (event.key === Qt.Key_Right && stage.videoMode) jump(5000)
        else if (!stage.videoMode && (event.key === Qt.Key_Plus || event.key === Qt.Key_Equal)) zoom = Math.min(8, zoom * 1.25)
        else if (!stage.videoMode && event.key === Qt.Key_Minus) zoom = Math.max(0.25, zoom / 1.25)
        else if (event.key === Qt.Key_F) { zoom = 1; photoPanX = 0; photoPanY = 0 }
        else return
        event.accepted = true
    }
    Rectangle {
        id: footer
        objectName: "hdrFooter"
        height: stage.videoMode ? 116 : 40
        anchors.left: parent.left
        anchors.right: parent.right
        anchors.bottom: parent.bottom
        color: "#181a1d"
        ColumnLayout {
            anchors.fill: parent
            anchors.margins: 10
            spacing: 4
            DarkSlider {
                objectName: "hdrSeek"
                Layout.fillWidth: true
                visible: stage.videoMode
                from: 0; to: Math.max(1, player.duration)
                value: player.position
                enabled: stage.ready && player.seekable
                palette.highlight: "#38bdf8"
                palette.mid: "#323842"
                Accessible.name: "播放進度"
                onMoved: player.position = value
            }
            RowLayout {
                Layout.fillWidth: true
                visible: stage.videoMode
                spacing: 10
                DarkButton {
                    objectName: "hdrPlayButton"
                    text: player.playbackState === MediaPlayer.PlayingState ? "暫停" : "播放"
                    enabled: stage.ready
                    onClicked: stage.togglePlay()
                    ToolTip.visible: hovered; ToolTip.text: "播放／暫停（空白鍵）"
                }
                Text { text: stage.timeText(player.position) + " / " + stage.timeText(player.duration); color: "#d4d7dc"; font.pixelSize: 14 }
                Item { Layout.fillWidth: true }
                Text { text: "音量"; color: "#8993a2"; font.pixelSize: 14 }
                DarkSlider {
                    objectName: "hdrVolume"
                    Layout.preferredWidth: 100
                    from: 0; to: 1; value: audio.volume
                    palette.highlight: "#38bdf8"; palette.mid: "#323842"
                    Accessible.name: "音量"
                    onMoved: audio.volume = value
                }
                DarkButton {
                    objectName: "hdrMoreButton"
                    text: "更多"
                    onClicked: moreMenu.open()
                    Menu {
                        id: moreMenu
                        objectName: "hdrMoreMenu"
                        palette.window: "#181a1d"
                        palette.text: "#d4d7dc"
                        palette.windowText: "#d4d7dc"
                        palette.buttonText: "#d4d7dc"
                        palette.highlight: "#183449"
                        Menu {
                            objectName: "hdrSpeedMenu"
                            title: "播放速度"
                            Repeater {
                                model: [0.5, 0.75, 1, 1.25, 1.5, 2]
                                MenuItem {
                                    required property real modelData
                                    text: modelData + "×"
                                    checkable: true
                                    autoExclusive: true
                                    checked: player.playbackRate === modelData
                                    onTriggered: player.playbackRate = modelData
                                }
                            }
                        }
                        MenuItem { text: "後退 5 秒"; onTriggered: stage.jump(-5000) }
                        MenuItem { text: "前進 5 秒"; onTriggered: stage.jump(5000) }
                    }
                }
                DarkButton { objectName: "hdrFullscreen"; text: stage.Window.window.visibility === Window.FullScreen ? "退出全螢幕" : "全螢幕"; onClicked: stage.toggleFullscreen() }
                DarkButton { objectName: "hdrClose"; text: "返回"; onClicked: stage.Window.window.close() }
            }
            Text {
                text: stage.note
                color: "#8993a2"
                font.pixelSize: 12
                Layout.fillWidth: true
                horizontalAlignment: Text.AlignHCenter
                elide: Text.ElideRight
            }
        }
    }
}
