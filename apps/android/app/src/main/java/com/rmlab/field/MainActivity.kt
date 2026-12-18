package com.rmlab.field

import android.Manifest
import android.annotation.SuppressLint
import android.content.ClipData
import android.content.ClipboardManager
import android.content.Context
import android.content.Intent
import android.content.pm.PackageManager
import android.graphics.Bitmap
import android.graphics.BitmapFactory
import android.net.Uri
import android.os.Build
import android.os.Bundle
import android.webkit.WebResourceRequest
import android.webkit.WebView
import android.webkit.WebViewClient
import androidx.activity.ComponentActivity
import androidx.activity.compose.rememberLauncherForActivityResult
import androidx.activity.compose.setContent
import androidx.activity.result.PickVisualMediaRequest
import androidx.activity.result.contract.ActivityResultContracts
import androidx.compose.foundation.Image
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.layout.width
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.text.KeyboardOptions
import androidx.compose.foundation.verticalScroll
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.filled.CameraAlt
import androidx.compose.material.icons.filled.ContentCopy
import androidx.compose.material.icons.filled.Dashboard
import androidx.compose.material.icons.filled.Delete
import androidx.compose.material.icons.filled.OpenInBrowser
import androidx.compose.material.icons.filled.PhotoLibrary
import androidx.compose.material.icons.filled.Refresh
import androidx.compose.material.icons.filled.Sync
import androidx.compose.material.icons.filled.VpnKey
import androidx.compose.material3.Button
import androidx.compose.material3.Card
import androidx.compose.material3.CardDefaults
import androidx.compose.material3.CircularProgressIndicator
import androidx.compose.material3.HorizontalDivider
import androidx.compose.material3.Icon
import androidx.compose.material3.IconButton
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.NavigationBar
import androidx.compose.material3.NavigationBarItem
import androidx.compose.material3.OutlinedButton
import androidx.compose.material3.OutlinedTextField
import androidx.compose.material3.Scaffold
import androidx.compose.material3.Switch
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton
import androidx.compose.material3.darkColorScheme
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableIntStateOf
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.rememberCoroutineScope
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.graphics.asImageBitmap
import androidx.compose.ui.layout.ContentScale
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.text.font.FontFamily
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.input.KeyboardType
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import androidx.compose.ui.viewinterop.AndroidView
import androidx.core.content.ContextCompat
import androidx.core.content.FileProvider
import androidx.lifecycle.compose.collectAsStateWithLifecycle
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext
import java.io.File
import java.util.Locale

class MainActivity : ComponentActivity() {
    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        val colors = darkColorScheme(
            primary = Color(0xFF7AA2CE),
            secondary = Color(0xFF7DCEA0),
            background = Color(0xFF111417),
            surface = Color(0xFF181D22),
            surfaceVariant = Color(0xFF20272E),
        )
        setContent {
            MaterialTheme(colorScheme = colors) {
                AppRoot()
            }
        }
    }
}

@Composable
private fun AppRoot() {
    val context = LocalContext.current
    val prefs = remember { Prefs(context) }
    val keys = remember { SshKeyManager(context) }
    val queue = remember { UploadQueue(context) }
    val tunnelState by TunnelService.state.collectAsStateWithLifecycle()
    var selectedTab by remember { mutableIntStateOf(0) }
    var useTunnel by remember { mutableStateOf(prefs.useTunnel) }
    var lanUrl by remember { mutableStateOf(prefs.lanUrl) }

    val tunnelConnected = tunnelState is TunnelState.Connected
    val activeBaseUrl = remember(tunnelConnected, useTunnel, lanUrl, tunnelState) {
        when (val st = tunnelState) {
            is TunnelState.Connected -> st.localUrl
            else -> if (useTunnel) prefs.tunnelUrl() else lanUrl
        }
    }

    Scaffold(
        bottomBar = {
            NavigationBar {
                NavigationBarItem(
                    selected = selectedTab == 0,
                    onClick = { selectedTab = 0 },
                    icon = { Icon(Icons.Default.CameraAlt, contentDescription = "Capture") },
                    label = { Text("Capture") },
                )
                NavigationBarItem(
                    selected = selectedTab == 1,
                    onClick = { selectedTab = 1 },
                    icon = { Icon(Icons.Default.Dashboard, contentDescription = "Dashboard") },
                    label = { Text("Dashboard") },
                )
                NavigationBarItem(
                    selected = selectedTab == 2,
                    onClick = { selectedTab = 2 },
                    icon = { Icon(Icons.Default.VpnKey, contentDescription = "Tunnel") },
                    label = { Text("Tunnel") },
                )
            }
        }
    ) { padding ->
        Column(modifier = Modifier.fillMaxSize().padding(padding)) {
            when (selectedTab) {
                0 -> CaptureScreen(
                    activeBaseUrl = activeBaseUrl,
                    tunnelState = tunnelState,
                    queue = queue,
                )
                1 -> DashboardScreen(
                    activeBaseUrl = activeBaseUrl,
                    tunnelState = tunnelState,
                    onOpenTunnelTab = { selectedTab = 2 },
                )
                2 -> TunnelScreen(
                    prefs = prefs,
                    keys = keys,
                    tunnelState = tunnelState,
                    useTunnel = useTunnel,
                    onUseTunnelChange = {
                        useTunnel = it
                        prefs.useTunnel = it
                    },
                    onLanUrlChange = { lanUrl = it },
                )
            }
        }
    }
}

@Composable
private fun CaptureScreen(
    activeBaseUrl: String,
    tunnelState: TunnelState,
    queue: UploadQueue,
) {
    val context = LocalContext.current
    val scope = rememberCoroutineScope()
    var selectedUri by remember { mutableStateOf<Uri?>(null) }
    var previewBitmap by remember { mutableStateOf<Bitmap?>(null) }
    var pendingCameraUri by remember { mutableStateOf<Uri?>(null) }
    var note by remember { mutableStateOf("") }
    var tags by remember { mutableStateOf("") }
    var pinOnMap by remember { mutableStateOf(false) }
    var gpsFix by remember { mutableStateOf<GpsFix?>(null) }
    var gpsLoading by remember { mutableStateOf(false) }
    var busy by remember { mutableStateOf(false) }
    var statusMsg by remember { mutableStateOf("") }
    var queuedItems by remember { mutableStateOf(queue.list()) }

    fun refreshQueue() {
        queuedItems = queue.list()
    }

    fun requestGps() {
        val granted = ContextCompat.checkSelfPermission(
            context, Manifest.permission.ACCESS_FINE_LOCATION
        ) == PackageManager.PERMISSION_GRANTED || ContextCompat.checkSelfPermission(
            context, Manifest.permission.ACCESS_COARSE_LOCATION
        ) == PackageManager.PERMISSION_GRANTED
        if (!granted) return
        gpsLoading = true
        scope.launch {
            gpsFix = LocationHelper.fetchCurrentLocation(context)
            gpsLoading = false
        }
    }

    val permLauncher = rememberLauncherForActivityResult(
        ActivityResultContracts.RequestMultiplePermissions()
    ) { results ->
        val locOk = results[Manifest.permission.ACCESS_FINE_LOCATION] == true ||
            results[Manifest.permission.ACCESS_COARSE_LOCATION] == true
        if (locOk) requestGps()
    }

    val cameraLauncher = rememberLauncherForActivityResult(
        ActivityResultContracts.TakePicture()
    ) { ok ->
        if (ok && pendingCameraUri != null) {
            selectedUri = pendingCameraUri
            requestGps()
        }
    }

    val pickerLauncher = rememberLauncherForActivityResult(
        ActivityResultContracts.PickVisualMedia()
    ) { uri ->
        if (uri != null) {
            selectedUri = uri
            scope.launch {
                val exif = withContext(Dispatchers.IO) { LocationHelper.readExifLocation(context, uri) }
                if (exif != null) {
                    gpsFix = exif
                } else {
                    requestGps()
                }
            }
        }
    }

    LaunchedEffect(Unit) {
        val perms = mutableListOf(
            Manifest.permission.ACCESS_FINE_LOCATION,
            Manifest.permission.ACCESS_COARSE_LOCATION,
            Manifest.permission.CAMERA,
        )
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU) {
            perms.add(Manifest.permission.POST_NOTIFICATIONS)
        }
        val missing = perms.filter {
            ContextCompat.checkSelfPermission(context, it) != PackageManager.PERMISSION_GRANTED
        }
        if (missing.isEmpty()) requestGps()
    }

    LaunchedEffect(selectedUri) {
        val uri = selectedUri
        previewBitmap = if (uri == null) null else withContext(Dispatchers.IO) {
            decodePreview(context, uri)
        }
    }

    fun launchCamera() {
        val camOk = ContextCompat.checkSelfPermission(
            context, Manifest.permission.CAMERA
        ) == PackageManager.PERMISSION_GRANTED
        if (!camOk) {
            permLauncher.launch(arrayOf(Manifest.permission.CAMERA, Manifest.permission.ACCESS_FINE_LOCATION))
            return
        }
        val dir = File(context.cacheDir, "camera").apply { mkdirs() }
        val file = File(dir, "capture_${System.currentTimeMillis()}.jpg")
        val uri = FileProvider.getUriForFile(context, "${context.packageName}.fileprovider", file)
        pendingCameraUri = uri
        cameraLauncher.launch(uri)
    }

    Column(
        modifier = Modifier
            .fillMaxSize()
            .verticalScroll(rememberScrollState())
            .padding(16.dp),
        verticalArrangement = Arrangement.spacedBy(12.dp),
    ) {
        Text("Field Capture", style = MaterialTheme.typography.headlineSmall, fontWeight = FontWeight.SemiBold)
        Text(
            text = "Target: $activeBaseUrl" + when (tunnelState) {
                is TunnelState.Connected -> " (SSH tunnel)"
                is TunnelState.Connecting -> " (connecting…)"
                else -> ""
            },
            style = MaterialTheme.typography.bodySmall,
            color = MaterialTheme.colorScheme.onSurfaceVariant,
        )

        Row(horizontalArrangement = Arrangement.spacedBy(8.dp), modifier = Modifier.fillMaxWidth()) {
            Button(onClick = { launchCamera() }, modifier = Modifier.weight(1f)) {
                Icon(Icons.Default.CameraAlt, contentDescription = null)
                Spacer(Modifier.width(6.dp))
                Text("Take photo")
            }
            OutlinedButton(
                onClick = {
                    pickerLauncher.launch(PickVisualMediaRequest(ActivityResultContracts.PickVisualMedia.ImageOnly))
                },
                modifier = Modifier.weight(1f),
            ) {
                Icon(Icons.Default.PhotoLibrary, contentDescription = null)
                Spacer(Modifier.width(6.dp))
                Text("Gallery")
            }
        }

        previewBitmap?.let { bmp ->
            Card(modifier = Modifier.fillMaxWidth()) {
                Image(
                    bitmap = bmp.asImageBitmap(),
                    contentDescription = "Selected photo",
                    contentScale = ContentScale.Crop,
                    modifier = Modifier.fillMaxWidth().height(200.dp),
                )
            }
        }

        Card(
            colors = CardDefaults.cardColors(containerColor = MaterialTheme.colorScheme.surfaceVariant),
            modifier = Modifier.fillMaxWidth(),
        ) {
            Row(
                modifier = Modifier.fillMaxWidth().padding(12.dp),
                verticalAlignment = Alignment.CenterVertically,
                horizontalArrangement = Arrangement.SpaceBetween,
            ) {
                Column(modifier = Modifier.weight(1f)) {
                    Text("GPS location", style = MaterialTheme.typography.labelLarge)
                    val fix = gpsFix
                    Text(
                        text = when {
                            gpsLoading -> "Acquiring fix…"
                            fix != null -> {
                                val coords = String.format(Locale.US, "%.6f, %.6f", fix.latitude, fix.longitude)
                                val acc = fix.accuracyM?.let { " (±${it.toInt()}m)" } ?: ""
                                "$coords$acc · ${fix.source}"
                            }
                            else -> "No fix yet — tap refresh or grant location permission"
                        },
                        style = MaterialTheme.typography.bodySmall,
                        fontFamily = FontFamily.Monospace,
                    )
                }
                IconButton(onClick = {
                    val granted = ContextCompat.checkSelfPermission(
                        context, Manifest.permission.ACCESS_FINE_LOCATION
                    ) == PackageManager.PERMISSION_GRANTED
                    if (granted) requestGps()
                    else permLauncher.launch(
                        arrayOf(Manifest.permission.ACCESS_FINE_LOCATION, Manifest.permission.ACCESS_COARSE_LOCATION)
                    )
                }) {
                    if (gpsLoading) CircularProgressIndicator(modifier = Modifier.size(18.dp), strokeWidth = 2.dp)
                    else Icon(Icons.Default.Refresh, contentDescription = "Refresh GPS")
                }
            }
        }

        OutlinedTextField(
            value = note,
            onValueChange = { note = it },
            label = { Text("Note / description") },
            modifier = Modifier.fillMaxWidth(),
            minLines = 2,
        )
        OutlinedTextField(
            value = tags,
            onValueChange = { tags = it },
            label = { Text("Tags (comma-separated)") },
            placeholder = { Text("wildlife, fence, water") },
            modifier = Modifier.fillMaxWidth(),
            singleLine = true,
        )

        Row(
            modifier = Modifier.fillMaxWidth(),
            verticalAlignment = Alignment.CenterVertically,
            horizontalArrangement = Arrangement.SpaceBetween,
        ) {
            Column(modifier = Modifier.weight(1f)) {
                Text("Pin on map", style = MaterialTheme.typography.bodyMedium)
                Text(
                    "Also add a camera marker at this GPS coordinate",
                    style = MaterialTheme.typography.bodySmall,
                    color = MaterialTheme.colorScheme.onSurfaceVariant,
                )
            }
            Switch(checked = pinOnMap, onCheckedChange = { pinOnMap = it }, enabled = gpsFix != null)
        }

        Button(
            onClick = {
                val uri = selectedUri ?: return@Button
                busy = true
                statusMsg = "Saving & uploading…"
                scope.launch {
                    try {
                        val item = queue.enqueue(uri, note, tags, gpsFix, pinOnMap && gpsFix != null)
                        refreshQueue()
                        val res = queue.uploadOne(activeBaseUrl, item)
                        refreshQueue()
                        if (res.isSuccess) {
                            statusMsg = "Uploaded!"
                            selectedUri = null
                            note = ""
                            tags = ""
                            pinOnMap = false
                        } else {
                            statusMsg = "Saved to offline queue (${res.exceptionOrNull()?.message ?: "offline"})"
                            selectedUri = null
                            note = ""
                            tags = ""
                        }
                    } catch (exc: Exception) {
                        statusMsg = "Error: ${exc.message}"
                    } finally {
                        busy = false
                    }
                }
            },
            enabled = selectedUri != null && !busy,
            modifier = Modifier.fillMaxWidth(),
        ) {
            if (busy) {
                CircularProgressIndicator(modifier = Modifier.size(18.dp), strokeWidth = 2.dp)
                Spacer(Modifier.width(8.dp))
            }
            Text("Upload (or queue offline)")
        }

        if (statusMsg.isNotBlank()) {
            Text(statusMsg, style = MaterialTheme.typography.bodySmall, color = MaterialTheme.colorScheme.secondary)
        }

        HorizontalDivider(modifier = Modifier.padding(vertical = 4.dp))

        Row(
            modifier = Modifier.fillMaxWidth(),
            verticalAlignment = Alignment.CenterVertically,
            horizontalArrangement = Arrangement.SpaceBetween,
        ) {
            Text("Pending queue (${queuedItems.size})", style = MaterialTheme.typography.titleMedium)
            if (queuedItems.isNotEmpty()) {
                TextButton(
                    enabled = !busy,
                    onClick = {
                        busy = true
                        statusMsg = "Syncing queue…"
                        scope.launch {
                            val (ok, fail) = queue.syncAll(activeBaseUrl)
                            refreshQueue()
                            statusMsg = "Synced: $ok uploaded, $fail remaining."
                            busy = false
                        }
                    },
                ) {
                    Icon(Icons.Default.Sync, contentDescription = null)
                    Spacer(Modifier.width(4.dp))
                    Text("Sync all")
                }
            }
        }

        if (queuedItems.isEmpty()) {
            Text("No queued uploads.", style = MaterialTheme.typography.bodySmall, color = MaterialTheme.colorScheme.onSurfaceVariant)
        } else {
            for (item in queuedItems) {
                Card(modifier = Modifier.fillMaxWidth()) {
                    Row(
                        modifier = Modifier.fillMaxWidth().padding(10.dp),
                        verticalAlignment = Alignment.CenterVertically,
                    ) {
                        Column(modifier = Modifier.weight(1f)) {
                            Text(item.note.ifBlank { item.fileName }, style = MaterialTheme.typography.bodyMedium)
                            val gps = if (item.latitude != null && item.longitude != null) {
                                String.format(Locale.US, "%.5f, %.5f", item.latitude, item.longitude)
                            } else "no GPS"
                            Text(
                                text = listOfNotNull(gps, if (item.createFeature) "pin" else null, item.tags.ifBlank { null }).joinToString(" · "),
                                style = MaterialTheme.typography.bodySmall,
                                color = MaterialTheme.colorScheme.onSurfaceVariant,
                            )
                            if (!item.error.isNullOrBlank()) {
                                Text(item.error, style = MaterialTheme.typography.bodySmall, color = MaterialTheme.colorScheme.error)
                            }
                        }
                        IconButton(onClick = {
                            queue.remove(item.id)
                            refreshQueue()
                        }) {
                            Icon(Icons.Default.Delete, contentDescription = "Delete queued item")
                        }
                    }
                }
            }
        }
    }
}

@SuppressLint("SetJavaScriptEnabled")
@Composable
private fun DashboardScreen(
    activeBaseUrl: String,
    tunnelState: TunnelState,
    onOpenTunnelTab: () -> Unit,
) {
    val context = LocalContext.current
    var webViewRef by remember { mutableStateOf<WebView?>(null) }

    Column(modifier = Modifier.fillMaxSize()) {
        Row(
            modifier = Modifier.fillMaxWidth().padding(horizontal = 12.dp, vertical = 6.dp),
            verticalAlignment = Alignment.CenterVertically,
            horizontalArrangement = Arrangement.SpaceBetween,
        ) {
            Column(modifier = Modifier.weight(1f)) {
                Text("Dashboard", style = MaterialTheme.typography.titleMedium)
                Text(
                    text = activeBaseUrl + if (tunnelState is TunnelState.Connected) " · tunnel up" else "",
                    style = MaterialTheme.typography.bodySmall,
                    fontFamily = FontFamily.Monospace,
                    color = MaterialTheme.colorScheme.onSurfaceVariant,
                )
            }
            IconButton(onClick = { webViewRef?.reload() }) {
                Icon(Icons.Default.Refresh, contentDescription = "Reload")
            }
            IconButton(onClick = {
                context.startActivity(Intent(Intent.ACTION_VIEW, Uri.parse(activeBaseUrl)))
            }) {
                Icon(Icons.Default.OpenInBrowser, contentDescription = "Open in browser")
            }
            TextButton(onClick = onOpenTunnelTab) {
                Text(if (tunnelState is TunnelState.Connected) "Tunnel" else "Connect")
            }
        }
        HorizontalDivider()
        AndroidView(
            modifier = Modifier.fillMaxSize(),
            factory = { ctx ->
                WebView(ctx).apply {
                    settings.javaScriptEnabled = true
                    settings.domStorageEnabled = true
                    settings.databaseEnabled = true
                    webViewClient = object : WebViewClient() {
                        override fun shouldOverrideUrlLoading(view: WebView?, request: WebResourceRequest?): Boolean {
                            return false
                        }
                    }
                    loadUrl(activeBaseUrl)
                    webViewRef = this
                }
            },
            update = { wv ->
                if (wv.url == null || !wv.url!!.startsWith(activeBaseUrl)) {
                    wv.loadUrl(activeBaseUrl)
                }
            },
        )
    }
}

@Composable
private fun TunnelScreen(
    prefs: Prefs,
    keys: SshKeyManager,
    tunnelState: TunnelState,
    useTunnel: Boolean,
    onUseTunnelChange: (Boolean) -> Unit,
    onLanUrlChange: (String) -> Unit,
) {
    val context = LocalContext.current
    var lanUrl by remember { mutableStateOf(prefs.lanUrl) }
    var sshHost by remember { mutableStateOf(prefs.sshHost) }
    var sshPort by remember { mutableStateOf(prefs.sshPort.toString()) }
    var sshUser by remember { mutableStateOf(prefs.sshUser) }
    var localPort by remember { mutableStateOf(prefs.localPort.toString()) }
    var pubKey by remember { mutableStateOf(keys.publicKey() ?: "") }
    var pinnedKey by remember { mutableStateOf(prefs.pinnedHostKey ?: "") }
    var msg by remember { mutableStateOf("") }

    fun saveAll() {
        prefs.lanUrl = lanUrl
        prefs.sshHost = sshHost
        prefs.sshPort = sshPort.toIntOrNull() ?: 22
        prefs.sshUser = sshUser
        prefs.localPort = localPort.toIntOrNull() ?: 18080
        onLanUrlChange(prefs.lanUrl)
        msg = "Settings saved."
    }

    val notifLauncher = rememberLauncherForActivityResult(
        ActivityResultContracts.RequestPermission()
    ) {
        TunnelService.connect(context)
    }

    Column(
        modifier = Modifier
            .fillMaxSize()
            .verticalScroll(rememberScrollState())
            .padding(16.dp),
        verticalArrangement = Arrangement.spacedBy(12.dp),
    ) {
        Text("SSH Tunnel & Settings", style = MaterialTheme.typography.headlineSmall, fontWeight = FontWeight.SemiBold)

        val (bannerText, bannerColor) = when (tunnelState) {
            is TunnelState.Connected -> "Connected: ${tunnelState.localUrl} → ${tunnelState.target}" to Color(0xFF1F3A2C)
            is TunnelState.Connecting -> "Connecting to ${tunnelState.target}…" to Color(0xFF3A341F)
            is TunnelState.Error -> "Error: ${tunnelState.message}" to Color(0xFF3D2020)
            TunnelState.Disconnected -> "Disconnected" to MaterialTheme.colorScheme.surfaceVariant
        }
        Card(
            colors = CardDefaults.cardColors(containerColor = bannerColor),
            modifier = Modifier.fillMaxWidth(),
        ) {
            Text(bannerText, modifier = Modifier.padding(12.dp), style = MaterialTheme.typography.bodyMedium)
        }

        Row(horizontalArrangement = Arrangement.spacedBy(8.dp), modifier = Modifier.fillMaxWidth()) {
            val isRunning = tunnelState is TunnelState.Connected || tunnelState is TunnelState.Connecting
            Button(
                onClick = {
                    saveAll()
                    onUseTunnelChange(true)
                    if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU &&
                        ContextCompat.checkSelfPermission(context, Manifest.permission.POST_NOTIFICATIONS) != PackageManager.PERMISSION_GRANTED
                    ) {
                        notifLauncher.launch(Manifest.permission.POST_NOTIFICATIONS)
                    } else {
                        TunnelService.connect(context)
                    }
                },
                enabled = !isRunning,
                modifier = Modifier.weight(1f),
            ) {
                Text("Connect tunnel")
            }
            OutlinedButton(
                onClick = { TunnelService.disconnect(context) },
                enabled = isRunning,
                modifier = Modifier.weight(1f),
            ) {
                Text("Disconnect")
            }
        }

        Row(
            modifier = Modifier.fillMaxWidth(),
            verticalAlignment = Alignment.CenterVertically,
            horizontalArrangement = Arrangement.SpaceBetween,
        ) {
            Column(modifier = Modifier.weight(1f)) {
                Text("Prefer SSH tunnel endpoint")
                Text(
                    "Off = use LAN URL directly when on property Wi-Fi",
                    style = MaterialTheme.typography.bodySmall,
                    color = MaterialTheme.colorScheme.onSurfaceVariant,
                )
            }
            Switch(checked = useTunnel, onCheckedChange = onUseTunnelChange)
        }

        HorizontalDivider()

        OutlinedTextField(
            value = lanUrl,
            onValueChange = { lanUrl = it },
            label = { Text("LAN dashboard URL") },
            placeholder = { Text("http://192.168.1.12:8080") },
            modifier = Modifier.fillMaxWidth(),
            singleLine = true,
        )
        OutlinedTextField(
            value = sshHost,
            onValueChange = { sshHost = it },
            label = { Text("SSH host (public IP or DDNS)") },
            placeholder = { Text("myproperty.duckdns.org") },
            modifier = Modifier.fillMaxWidth(),
            singleLine = true,
        )
        Row(horizontalArrangement = Arrangement.spacedBy(8.dp), modifier = Modifier.fillMaxWidth()) {
            OutlinedTextField(
                value = sshUser,
                onValueChange = { sshUser = it },
                label = { Text("SSH user") },
                modifier = Modifier.weight(1f),
                singleLine = true,
            )
            OutlinedTextField(
                value = sshPort,
                onValueChange = { sshPort = it.filter(Char::isDigit) },
                label = { Text("SSH port") },
                keyboardOptions = KeyboardOptions(keyboardType = KeyboardType.Number),
                modifier = Modifier.width(110.dp),
                singleLine = true,
            )
        }
        OutlinedTextField(
            value = localPort,
            onValueChange = { localPort = it.filter(Char::isDigit) },
            label = { Text("Local forwarded port") },
            keyboardOptions = KeyboardOptions(keyboardType = KeyboardType.Number),
            modifier = Modifier.fillMaxWidth(),
            singleLine = true,
        )

        Button(onClick = { saveAll() }, modifier = Modifier.fillMaxWidth()) {
            Text("Save settings")
        }

        HorizontalDivider()

        Text("SSH key (key-only auth)", style = MaterialTheme.typography.titleMedium)
        if (pubKey.isBlank()) {
            Text(
                "No key generated yet. Generate one, copy the public key, and run sudo ./scripts/setup-tunnel-user.sh \"<pubkey>\" on the hub.",
                style = MaterialTheme.typography.bodySmall,
                color = MaterialTheme.colorScheme.onSurfaceVariant,
            )
            Button(onClick = {
                try {
                    pubKey = keys.generateKey("rmlab-field")
                    msg = "Generated SSH keypair."
                } catch (exc: Exception) {
                    msg = "Key generation failed: ${exc.message}"
                }
            }) {
                Text("Generate SSH key")
            }
        } else {
            Card(modifier = Modifier.fillMaxWidth()) {
                Text(
                    pubKey,
                    fontFamily = FontFamily.Monospace,
                    fontSize = 11.sp,
                    modifier = Modifier.padding(10.dp),
                )
            }
            Row(horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                OutlinedButton(onClick = {
                    val cm = context.getSystemService(Context.CLIPBOARD_SERVICE) as ClipboardManager
                    cm.setPrimaryClip(ClipData.newPlainText("rmlab-ssh-pubkey", pubKey))
                    msg = "Copied public key."
                }) {
                    Icon(Icons.Default.ContentCopy, contentDescription = null)
                    Spacer(Modifier.width(6.dp))
                    Text("Copy public key")
                }
                TextButton(onClick = {
                    keys.deleteKey()
                    pubKey = ""
                    msg = "Deleted keypair."
                }) {
                    Text("Delete key")
                }
            }
        }

        if (pinnedKey.isNotBlank()) {
            Text("Pinned host key: $pinnedKey", style = MaterialTheme.typography.bodySmall, fontFamily = FontFamily.Monospace)
            TextButton(onClick = {
                prefs.pinnedHostKey = null
                pinnedKey = ""
                msg = "Cleared pinned host key."
            }) {
                Text("Reset pinned host key")
            }
        }

        if (msg.isNotBlank()) {
            Text(msg, style = MaterialTheme.typography.bodySmall, color = MaterialTheme.colorScheme.secondary)
        }
    }
}

private fun decodePreview(context: Context, uri: Uri): Bitmap? {
    return try {
        val opts = BitmapFactory.Options().apply { inJustDecodeBounds = true }
        context.contentResolver.openInputStream(uri)?.use { BitmapFactory.decodeStream(it, null, opts) }
        var sample = 1
        while (opts.outWidth / sample > 1200 || opts.outHeight / sample > 1200) sample *= 2
        val decodeOpts = BitmapFactory.Options().apply { inSampleSize = sample }
        context.contentResolver.openInputStream(uri)?.use { BitmapFactory.decodeStream(it, null, decodeOpts) }
    } catch (_: Exception) {
        null
    }
}
