package com.rmlab.field

import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.app.Service
import android.content.Context
import android.content.Intent
import android.content.pm.ServiceInfo
import android.os.Build
import android.os.IBinder
import android.util.Base64
import androidx.core.app.NotificationCompat
import androidx.core.app.ServiceCompat
import com.jcraft.jsch.HostKey
import com.jcraft.jsch.HostKeyRepository
import com.jcraft.jsch.JSch
import com.jcraft.jsch.Session
import com.jcraft.jsch.UserInfo
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.Job
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.cancel
import kotlinx.coroutines.delay
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asStateFlow
import kotlinx.coroutines.isActive
import kotlinx.coroutines.launch
import org.bouncycastle.jce.provider.BouncyCastleProvider
import java.security.MessageDigest
import java.security.Security

sealed class TunnelState {
    data object Disconnected : TunnelState()
    data class Connecting(val target: String) : TunnelState()
    data class Connected(val target: String, val localUrl: String) : TunnelState()
    data class Error(val message: String) : TunnelState()
}

class TunnelService : Service() {
    private val scope = CoroutineScope(SupervisorJob() + Dispatchers.IO)
    private var connectJob: Job? = null
    @Volatile
    private var session: Session? = null

    override fun onBind(intent: Intent?): IBinder? = null

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        when (intent?.action) {
            ACTION_DISCONNECT -> {
                disconnectInternal(updateState = true)
                stopSelf()
            }
            else -> {
                ensureChannel()
                ServiceCompat.startForeground(
                    this,
                    NOTIF_ID,
                    buildNotification("Connecting SSH tunnel…", connected = false),
                    ServiceInfo.FOREGROUND_SERVICE_TYPE_DATA_SYNC,
                )
                startTunnel()
            }
        }
        return START_NOT_STICKY
    }

    override fun onDestroy() {
        disconnectInternal(updateState = false)
        scope.cancel()
        super.onDestroy()
    }

    private fun startTunnel() {
        connectJob?.cancel()
        disconnectInternal(updateState = false)

        val prefs = Prefs(this)
        val keys = SshKeyManager(this)
        val host = prefs.sshHost
        val port = prefs.sshPort
        val user = prefs.sshUser
        val localPort = prefs.localPort
        val remotePort = prefs.remotePort

        if (host.isBlank() || user.isBlank()) {
            _state.value = TunnelState.Error("Configure SSH host and username first.")
            stopSelf()
            return
        }
        if (!keys.hasKey()) {
            _state.value = TunnelState.Error("Generate an SSH key in Settings and install it on the hub first.")
            stopSelf()
            return
        }

        val target = "$user@$host:$port"
        _state.value = TunnelState.Connecting(target)
        updateNotification("Connecting to $target…", connected = false)

        connectJob = scope.launch {
            try {
                installBouncyCastleIfNeeded()
                val jsch = JSch()
                jsch.hostKeyRepository = TofuHostKeyRepository(prefs)
                jsch.addIdentity(keys.privateKeyFile.absolutePath)

                val sess = jsch.getSession(user, host, port)
                sess.setConfig("StrictHostKeyChecking", "yes")
                sess.setConfig("PreferredAuthentications", "publickey")
                sess.serverAliveInterval = 20_000
                sess.serverAliveCountMax = 3
                sess.connect(15_000)

                sess.setPortForwardingL("127.0.0.1", localPort, "127.0.0.1", remotePort)
                session = sess

                val localUrl = "http://127.0.0.1:$localPort"
                _state.value = TunnelState.Connected(target, localUrl)
                updateNotification("Connected: $localUrl → $host", connected = true)

                while (isActive && sess.isConnected) {
                    delay(2_000)
                }
                if (isActive) {
                    _state.value = TunnelState.Error("SSH tunnel disconnected.")
                    stopSelf()
                }
            } catch (exc: Exception) {
                val msg = exc.message?.takeIf { it.isNotBlank() } ?: exc.javaClass.simpleName
                _state.value = TunnelState.Error(msg)
                disconnectInternal(updateState = false)
                stopSelf()
            }
        }
    }

    private fun disconnectInternal(updateState: Boolean) {
        val sess = session
        session = null
        try {
            sess?.disconnect()
        } catch (_: Exception) {
        }
        if (updateState) {
            _state.value = TunnelState.Disconnected
        }
    }

    private fun ensureChannel() {
        val nm = getSystemService(NotificationManager::class.java) ?: return
        val existing = nm.getNotificationChannel(CHANNEL_ID)
        if (existing == null) {
            nm.createNotificationChannel(
                NotificationChannel(
                    CHANNEL_ID,
                    "SSH Tunnel",
                    NotificationManager.IMPORTANCE_LOW,
                ).apply {
                    description = "Keeps the SSH tunnel to Remote Monitor Lab open"
                }
            )
        }
    }

    private fun updateNotification(text: String, connected: Boolean) {
        val nm = getSystemService(NotificationManager::class.java) ?: return
        nm.notify(NOTIF_ID, buildNotification(text, connected))
    }

    private fun buildNotification(text: String, connected: Boolean): Notification {
        val openIntent = PendingIntent.getActivity(
            this,
            0,
            Intent(this, MainActivity::class.java).apply {
                flags = Intent.FLAG_ACTIVITY_SINGLE_TOP
            },
            PendingIntent.FLAG_IMMUTABLE or PendingIntent.FLAG_UPDATE_CURRENT,
        )
        val stopIntent = PendingIntent.getService(
            this,
            1,
            Intent(this, TunnelService::class.java).apply { action = ACTION_DISCONNECT },
            PendingIntent.FLAG_IMMUTABLE or PendingIntent.FLAG_UPDATE_CURRENT,
        )
        val icon = if (connected) android.R.drawable.presence_online else android.R.drawable.presence_away
        return NotificationCompat.Builder(this, CHANNEL_ID)
            .setSmallIcon(icon)
            .setContentTitle("RM Lab SSH Tunnel")
            .setContentText(text)
            .setOngoing(true)
            .setContentIntent(openIntent)
            .addAction(android.R.drawable.ic_menu_close_clear_cancel, "Disconnect", stopIntent)
            .build()
    }

    private class TofuHostKeyRepository(private val prefs: Prefs) : HostKeyRepository {
        override fun check(host: String?, key: ByteArray?): Int {
            if (host.isNullOrBlank() || key == null) return HostKeyRepository.NOT_INCLUDED
            val digest = MessageDigest.getInstance("SHA-256").digest(key)
            val fp = "SHA256:" + Base64.encodeToString(digest, Base64.NO_PADDING or Base64.NO_WRAP)
            val entry = "$host $fp"
            val pinned = prefs.pinnedHostKey
            if (pinned == null) {
                prefs.pinnedHostKey = entry
                return HostKeyRepository.OK
            }
            return if (pinned == entry) HostKeyRepository.OK else HostKeyRepository.CHANGED
        }

        override fun add(hostkey: HostKey?, ui: UserInfo?) {}
        override fun remove(host: String?, type: String?) {}
        override fun remove(host: String?, type: String?, key: ByteArray?) {}
        override fun getKnownHostsRepositoryID(): String = "rmlab-tofu"
        override fun getHostKey(): Array<HostKey> = emptyArray()
        override fun getHostKey(host: String?, type: String?): Array<HostKey> = emptyArray()
    }

    companion object {
        private const val CHANNEL_ID = "rmlab_tunnel"
        private const val NOTIF_ID = 4201
        private const val ACTION_CONNECT = "com.rmlab.field.CONNECT"
        private const val ACTION_DISCONNECT = "com.rmlab.field.DISCONNECT"

        private val _state = MutableStateFlow<TunnelState>(TunnelState.Disconnected)
        val state: StateFlow<TunnelState> = _state.asStateFlow()

        @Volatile
        private var bcInstalled = false

        private fun installBouncyCastleIfNeeded() {
            if (bcInstalled) return
            synchronized(this) {
                if (bcInstalled) return
                try {
                    if (Build.VERSION.SDK_INT < Build.VERSION_CODES.TIRAMISU) {
                        Security.removeProvider("BC")
                        Security.addProvider(BouncyCastleProvider())
                    }
                } catch (_: Throwable) {
                }
                bcInstalled = true
            }
        }

        fun connect(context: Context) {
            val intent = Intent(context, TunnelService::class.java).apply { action = ACTION_CONNECT }
            context.startForegroundService(intent)
        }

        fun disconnect(context: Context) {
            val intent = Intent(context, TunnelService::class.java).apply { action = ACTION_DISCONNECT }
            context.startService(intent)
        }
    }
}
