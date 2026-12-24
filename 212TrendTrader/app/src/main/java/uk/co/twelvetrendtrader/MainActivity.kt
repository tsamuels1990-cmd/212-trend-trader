@file:OptIn(androidx.compose.material3.ExperimentalMaterial3Api::class)
package uk.co.twelvetrendtrader

import android.os.Bundle
import androidx.activity.ComponentActivity
import androidx.activity.compose.setContent
import androidx.compose.foundation.layout.*
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.verticalScroll
import androidx.compose.foundation.lazy.LazyColumn
import androidx.compose.foundation.lazy.items
import androidx.compose.foundation.text.KeyboardOptions
import androidx.compose.material3.*
import androidx.compose.runtime.*
import androidx.compose.ui.Modifier
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.text.input.KeyboardType
import androidx.compose.ui.text.input.PasswordVisualTransformation
import androidx.compose.ui.window.DialogProperties
import androidx.compose.ui.window.SecureFlagPolicy
import androidx.compose.ui.unit.dp
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.delay
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext
import okhttp3.MediaType.Companion.toMediaType
import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.RequestBody.Companion.toRequestBody
import org.json.JSONObject
import java.time.Instant
import java.time.ZoneId
import java.time.format.DateTimeFormatter
import java.util.Locale
import java.util.concurrent.TimeUnit

private const val BASE = "https://trendtrader212.duckdns.org"
private val http = OkHttpClient.Builder()
    .callTimeout(90, TimeUnit.SECONDS)
    .followRedirects(false)
    .followSslRedirects(false)
    .addInterceptor { chain -> chain.proceed(chain.request().newBuilder()
        .header("X-API-Key", BuildConfig.BACKEND_API_TOKEN).build()) }
    .build()

private suspend fun api(path: String, body: JSONObject? = null): JSONObject = withContext(Dispatchers.IO) {
    val builder = Request.Builder().url(BASE + path)
    if (body == null) builder.get() else builder.post(body.toString().toRequestBody("application/json".toMediaType()))
    http.newCall(builder.build()).execute().use { response ->
        val text = response.body?.string().orEmpty()
        val json = runCatching { JSONObject(text) }.getOrNull()
        if (!response.isSuccessful) throw Exception(json?.optString("detail")?.takeIf { it.isNotBlank() }
            ?: "Server returned HTTP ${response.code}")
        json ?: throw Exception("The server returned an invalid response")
    }
}

private fun JSONObject.number(key: String): Double? = if (has(key) && !isNull(key)) optDouble(key).takeIf { it.isFinite() } else null
private fun money(value: Double?): String = value?.let { String.format(Locale.UK, "£%,.2f", it) } ?: "—"
private fun modeName(mode: String): String = when (mode) { "live" -> "Live"; "practice" -> "Practice"; else -> "Paused" }
private fun timeLabel(value: Double?): String = value?.let {
    runCatching { Instant.ofEpochSecond(it.toLong()).atZone(ZoneId.systemDefault())
        .format(DateTimeFormatter.ofPattern("dd MMM HH:mm:ss")) }.getOrNull()
} ?: "Awaiting first update"
private val colors = darkColorScheme(primary = Color(0xFFB5A1F4), background = Color(0xFF0D1117),
    surface = Color(0xFF161B22), surfaceVariant = Color(0xFF222A35), onSurface = Color(0xFFE6EDF3),
    onBackground = Color(0xFFE6EDF3), error = Color(0xFFFF8585))

class MainActivity : ComponentActivity() {
    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        setContent { MaterialTheme(colorScheme = colors) { Surface(Modifier.fillMaxSize()) { AiApp() } } }
    }
}

@Composable
private fun AiApp() {
    val scope = rememberCoroutineScope()
    var viewed by remember { mutableStateOf("practice") }
    var control by remember { mutableStateOf<JSONObject?>(null) }
    var account by remember { mutableStateOf<JSONObject?>(null) }
    var error by remember { mutableStateOf<String?>(null) }
    var busy by remember { mutableStateOf(false) }
    var liveDialog by remember { mutableStateOf(false) }
    var budgetDialog by remember { mutableStateOf(false) }
    var apiDialog by remember { mutableStateOf(false) }
    var budgetText by remember { mutableStateOf("") }
    var dialogRevision by remember { mutableIntStateOf(0) }
    var notice by remember { mutableStateOf<String?>(null) }

    suspend fun load(mode: String, broker: Boolean = false) {
        busy = true
        try {
            val data = if (broker) api("/ai/accounts/$mode/refresh", JSONObject()) else api("/ai/accounts/$mode")
            val settings = api("/ai/control")
            if (viewed == mode) account = data
            control = settings
            error = null
            if (broker && data.optBoolean("refresh_pending")) notice = "The AI worker is busy. This view will update after its current cycle."
        } catch (e: kotlinx.coroutines.CancellationException) { throw e
        } catch (e: Exception) { error = e.message ?: "Unable to reach the server"
        } finally { busy = false }
    }

    suspend fun choose(mode: String, confirm: Boolean, revision: Int) {
        busy = true
        try {
            api("/ai/control", JSONObject().put("mode", mode).put("revision", revision).put("confirm_live", confirm))
            notice = "${modeName(mode)} requested. The server applies this at its next worker cycle; an order already in progress may finish."
            load(viewed)
        } catch (e: Exception) { error = e.message ?: "Mode change failed"
        } finally { busy = false }
    }

    LaunchedEffect(viewed) {
        account = null
        load(viewed)
        while (true) { delay(30_000); load(viewed) }
    }
    val requested = control?.optString("requested_mode", "paused") ?: "paused"
    val active = control?.optString("active_mode", "paused") ?: "paused"
    val readiness = control?.optJSONObject("live_readiness")
    val summary = account?.optJSONObject("summary")
    val positions = account?.optJSONArray("positions")?.let { array -> (0 until array.length()).map { array.getJSONObject(it) } } ?: emptyList()
    val stale = account?.optBoolean("stale", true) ?: true
    val good = Color(0xFF8CDBA8)

    Scaffold(topBar = { TopAppBar(title = { Text("212 AI Trader") }) }) { padding ->
        LazyColumn(Modifier.padding(padding).padding(horizontal = 16.dp), verticalArrangement = Arrangement.spacedBy(12.dp),
            contentPadding = PaddingValues(bottom = 28.dp)) {
            item {
                Card(Modifier.fillMaxWidth()) { Column(Modifier.padding(16.dp), verticalArrangement = Arrangement.spacedBy(8.dp)) {
                    Text("AI trading mode", style = MaterialTheme.typography.titleMedium)
                    Text(if (requested == active) modeName(active) else "${modeName(requested)} requested · ${modeName(active)} active",
                        style = MaterialTheme.typography.headlineSmall)
                    Text("The AI runs on the server while this app is closed. Switching changes new entries; existing positions stay managed.",
                        style = MaterialTheme.typography.bodySmall)
                    control?.optString("activation_error")?.takeIf { it.isNotBlank() && it != "null" }?.let { Text(it, color = MaterialTheme.colorScheme.error) }
                    Row(horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                        Button(enabled = !busy && control != null && requested != "practice", onClick = {
                            scope.launch { choose("practice", false, control!!.getInt("revision")) }
                        }) { Text("Practice") }
                        Button(enabled = !busy && control != null && requested != "live", onClick = {
                            dialogRevision = control!!.getInt("revision"); liveDialog = true
                        }) { Text("Live") }
                        OutlinedButton(enabled = !busy && control != null && requested != "paused", onClick = {
                            scope.launch { choose("paused", false, control!!.getInt("revision")) }
                        }) { Text("Pause buys") }
                    }
                    if (requested == "paused") Text("New buys are paused. Existing holdings and protective orders remain managed.")
                } }
            }
            item {
                Row(horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                    FilterChip(selected = viewed == "practice", onClick = { if (!busy) viewed = "practice" }, label = { Text("Practice account") })
                    FilterChip(selected = viewed == "live", onClick = { if (!busy) viewed = "live" }, label = { Text("Live account") })
                }
                Text("Viewing ${modeName(viewed).lowercase()} data does not change the trading mode.", style = MaterialTheme.typography.bodySmall)
            }
            item {
                Row(Modifier.fillMaxWidth(), horizontalArrangement = Arrangement.SpaceBetween) {
                    Column {
                        Text(timeLabel(account?.number("received_at")), style = MaterialTheme.typography.bodySmall)
                        if (stale) Text("Data is stale or unavailable", color = MaterialTheme.colorScheme.error)
                    }
                    OutlinedButton(enabled = !busy, onClick = { scope.launch { load(viewed, true) } }) { Text("Refresh") }
                }
                if (busy) LinearProgressIndicator(Modifier.fillMaxWidth())
                error?.let { Text(it, color = MaterialTheme.colorScheme.error) }
                account?.optString("error")?.takeIf { it.isNotBlank() && it != "null" }?.let {
                    Text(account?.optString("error_detail")?.takeIf { detail -> detail.isNotBlank() && detail != "null" } ?: "Last broker refresh failed. Displayed values may be older.", color = MaterialTheme.colorScheme.error)
                }
                notice?.let { Text(it, style = MaterialTheme.typography.bodySmall) }
            }
            item {
                Card(Modifier.fillMaxWidth()) { Column(Modifier.padding(16.dp), verticalArrangement = Arrangement.spacedBy(8.dp)) {
                    Text("${modeName(viewed)} account", style = MaterialTheme.typography.titleMedium)
                    Text(money(summary?.number("total_value")), style = MaterialTheme.typography.headlineLarge)
                    Row(Modifier.fillMaxWidth(), horizontalArrangement = Arrangement.SpaceBetween) {
                        Text("Cash ${money(summary?.number("cash"))}")
                        Text("Invested ${money(summary?.number("invested"))}")
                    }
                    val profit = summary?.number("unrealized_profit")
                    Text("Open profit/loss ${money(profit)}", color = if ((profit ?: 0.0) >= 0) good else MaterialTheme.colorScheme.error)
                    val pending = account?.number("pending_orders")?.toInt()?.toString() ?: "unknown"
                    Text("${positions.size} broker holdings · $pending pending orders")
                    if (viewed == "live") {
                        HorizontalDivider()
                        OutlinedButton(enabled = !busy && control != null, onClick = {
                            dialogRevision = control!!.getInt("revision"); apiDialog = true
                        }) { Text("API setup") }
                        Text("AI funding approved: ${money(account?.number("authorised_funding_gbp"))}")
                        Text("AI budget with returns: ${money(account?.number("ai_equity_budget_gbp"))}")
                        Text("Profits can be reinvested automatically. Approve extra funding after depositing it in Trading 212.", style = MaterialTheme.typography.bodySmall)
                        OutlinedButton(enabled = !busy && account?.number("authorised_funding_gbp") != null && control != null, onClick = {
                            budgetText = String.format(Locale.UK, "%.2f", account!!.number("authorised_funding_gbp"))
                            dialogRevision = control!!.getInt("revision"); budgetDialog = true
                        }) { Text("Change AI budget") }
                    } else {
                        val evaluation = account?.optJSONObject("evaluation")
                        evaluation?.number("net_pnl_since_freeze_gbp")?.let { pnl ->
                            HorizontalDivider()
                            Text("Since practice checkpoint: ${money(pnl)}", color = if (pnl >= 0) good else MaterialTheme.colorScheme.error)
                            Text("Checkpoint result updated ${evaluation.optString("updated_at", "—")}", style = MaterialTheme.typography.bodySmall)
                        }
                    }
                } }
            }
            item {
                val worker = account?.optJSONObject("worker")
                Text("AI status: ${worker?.optString("status")?.replace('_', ' ') ?: "awaiting first cycle"}", style = MaterialTheme.typography.bodyMedium)
                Text("${account?.optInt("active_cycles", 0) ?: 0} active trade cycles · ${account?.optInt("completed_cycles", 0) ?: 0} completed", style = MaterialTheme.typography.bodySmall)
                if (viewed == "live" && account?.optBoolean("ever_activated") != true) Text("Live execution has not been activated.")
            }
            if (positions.isEmpty()) item { Text(if (summary == null) "Account data is not available yet." else "No open holdings in this account.") }
            items(positions, key = { it.optString("ticker") }) { p ->
                Card(Modifier.fillMaxWidth()) { Column(Modifier.padding(16.dp), verticalArrangement = Arrangement.spacedBy(4.dp)) {
                    Text(p.optString("ticker").substringBefore('_'), style = MaterialTheme.typography.titleMedium)
                    p.optString("name").takeIf { it.isNotBlank() && it != "null" }?.let { Text(it) }
                    Text("Quantity ${p.number("quantity") ?: "—"}")
                    Text("Value ${money(p.number("value"))}")
                    val pnl = p.number("profit")
                    Text("Profit/loss ${money(pnl)}", color = if ((pnl ?: 0.0) >= 0) good else MaterialTheme.colorScheme.error)
                } }
            }
        }
    }
    if (apiDialog) ApiSetupDialog(revision = dialogRevision, onDismiss = { apiDialog = false }, onSaved = {
        apiDialog = false
        notice = "API key saved on the server. Read permissions verified; no test orders were sent."
        scope.launch { load(viewed) }
    })
    if (liveDialog) AlertDialog(onDismissRequest = { liveDialog = false }, title = { Text("Enable real-money AI trading?") },
        text = { Column(verticalArrangement = Arrangement.spacedBy(10.dp)) {
            Text("The AI will choose, buy and sell stocks in your live Trading 212 account using its approved budget. Your capital can lose value.")
            Text("Starting balance: ${money(readiness?.number("initial_capital_gbp"))}. Approved funding and trading returns remain separate from practice.")
            if (readiness?.optBoolean("ready") != true) Text(readiness?.optString("reason") ?: "Live setup is not ready. Refresh the live account first.", color = MaterialTheme.colorScheme.error)
        } }, confirmButton = {
            TextButton(enabled = !busy && readiness?.optBoolean("ready") == true, onClick = {
                liveDialog = false; scope.launch { choose("live", true, dialogRevision) }
            }) { Text("Enable live trading") }
        }, dismissButton = { TextButton(onClick = { liveDialog = false }) { Text("Cancel") } })
    if (budgetDialog) AlertDialog(onDismissRequest = { budgetDialog = false }, title = { Text("Change approved AI funding") },
        text = { Column(verticalArrangement = Arrangement.spacedBy(10.dp)) {
            Text("Enter the total funding you approve, excluding trading profits. Add extra funds in Trading 212 first. Profits remain available automatically.")
            OutlinedTextField(value = budgetText, onValueChange = { budgetText = it }, label = { Text("Approved funding (£)") },
                keyboardOptions = KeyboardOptions(keyboardType = KeyboardType.Decimal), singleLine = true)
            Text("Reducing this amount limits new buys. Existing holdings continue to be managed; this does not immediately sell them.", style = MaterialTheme.typography.bodySmall)
        } }, confirmButton = { TextButton(enabled = !busy && (budgetText.toDoubleOrNull()?.let { it.isFinite() && it > 0 } == true), onClick = {
            val amount = budgetText.toDouble(); budgetDialog = false
            scope.launch {
                busy = true
                try {
                    api("/ai/accounts/live/refresh", JSONObject())
                    api("/ai/funding", JSONObject().put("funding_gbp", amount).put("revision", dialogRevision))
                    notice = "AI funding updated. The new budget applies to new entries at the next worker cycle."
                    load(viewed)
                } catch (e: Exception) { error = e.message ?: "Budget change failed" } finally { busy = false }
            }
        }) { Text("Approve funding") } }, dismissButton = { TextButton(onClick = { budgetDialog = false }) { Text("Cancel") } })
}


@Composable
private fun ApiSetupDialog(revision: Int, onDismiss: () -> Unit, onSaved: () -> Unit) {
    val scope = rememberCoroutineScope()
    var key by remember { mutableStateOf("") }
    var secret by remember { mutableStateOf("") }
    var saving by remember { mutableStateOf(false) }
    var error by remember { mutableStateOf<String?>(null) }
    AlertDialog(onDismissRequest = { if (!saving) onDismiss() },
        properties = DialogProperties(securePolicy = SecureFlagPolicy.SecureOn),
        title = { Text("Trading 212 live API setup") },
        text = { Column(Modifier.verticalScroll(rememberScrollState()), verticalArrangement = Arrangement.spacedBy(10.dp)) {
            Text("Use a LIVE-account key with access to account data, holdings, orders, order history and instrument data. Enable placing and cancelling orders for automated trading.")
            Text("The key is sent over HTTPS and stored privately on your server. It is not saved on your phone. Checks only read data and do not place orders.", style = MaterialTheme.typography.bodySmall)
            OutlinedTextField(value = key, onValueChange = { key = it }, enabled = !saving,
                label = { Text("API key") }, visualTransformation = PasswordVisualTransformation(),
                keyboardOptions = KeyboardOptions(keyboardType = KeyboardType.Password, autoCorrectEnabled = false), singleLine = true)
            OutlinedTextField(value = secret, onValueChange = { secret = it }, enabled = !saving,
                label = { Text("API secret") }, visualTransformation = PasswordVisualTransformation(),
                keyboardOptions = KeyboardOptions(keyboardType = KeyboardType.Password, autoCorrectEnabled = false), singleLine = true)
            if (saving) { LinearProgressIndicator(Modifier.fillMaxWidth()); Text("Checking read permissions. This can take about a minute.") }
            error?.let { Text(it, color = MaterialTheme.colorScheme.error) }
        } },
        confirmButton = { TextButton(enabled = !saving && key.isNotBlank() && secret.isNotBlank(), onClick = {
            saving = true; error = null
            scope.launch {
                try {
                    api("/ai/credentials", JSONObject().put("api_key", key).put("api_secret", secret).put("revision", revision))
                    key = ""; secret = ""; onSaved()
                } catch (e: Exception) { error = e.message ?: "Could not save the API key" }
                finally { saving = false }
            }
        }) { Text("Check and save") } },
        dismissButton = { TextButton(enabled = !saving, onClick = { key = ""; secret = ""; onDismiss() }) { Text("Cancel") } })
}
