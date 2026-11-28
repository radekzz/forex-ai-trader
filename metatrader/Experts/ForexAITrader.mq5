//+------------------------------------------------------------------+
//| ForexAITrader.mq5                                                |
//| Demo-only execution bridge for the Forex AI Trader project.      |
//|                                                                  |
//| Risk limits are enforced HERE, independently of Python. Python   |
//| can only send candidate signals; it cannot relax any limit.      |
//+------------------------------------------------------------------+
#property copyright "Forex AI Trader"
#property version   "1.00"
#property description "Demo-only EA: localhost JSON bridge, independent risk manager, one-time smoke test."

#include <Trade\Trade.mqh>

//--- hard caps compiled into the EA: inputs can only be MORE restrictive
#define HARD_MAX_RISK_PERCENT        1.0
#define HARD_MAX_DAILY_LOSS_PERCENT  2.0
#define HARD_MAX_DRAWDOWN_PERCENT    10.0
#define HARD_MAX_OPEN_POSITIONS      3
#define HARD_MAX_SPREAD_POINTS       50
#define HARD_MAX_SMOKE_HOLD_SECONDS  60
#define EA_VERSION                   "1.00"

enum ENUM_BRIDGE_TRANSPORT
  {
   BRIDGE_FILE = 0,   // Common Files directory (default; no terminal whitelist needed)
   BRIDGE_HTTP = 1    // WebRequest to localhost (URL must be whitelisted in terminal options)
  };

//--- bridge
input ENUM_BRIDGE_TRANSPORT InpTransport = BRIDGE_FILE;
input string InpApiBase              = "http://127.0.0.1:8765";
input string InpApiToken             = "";
input int    InpHttpTimeoutMs        = 3000;
input int    InpTimerSeconds         = 2;
input int    InpBarsToSend           = 100;
input ENUM_TIMEFRAMES InpTimeframe   = PERIOD_M15;
//--- identity / permissions
input long   InpMagic                = 26112701;
input bool   InpAllowStrategyTrading = false;   // strategy-driven orders (off until a strategy is validated)
input bool   InpAllowSmokeTest       = true;    // one-time technical smoke test
input bool   InpKillSwitch           = false;   // emergency: block all new orders
//--- independent risk limits
input double InpRiskPercent          = 0.25;
input double InpMaxDailyLossPercent  = 1.0;
input double InpMaxDrawdownPercent   = 5.0;
input int    InpMaxOpenPositions     = 1;
input int    InpMaxSpreadPoints      = 30;
input double InpMinFreeMarginPercent = 50.0;
input int    InpMinSlPoints          = 50;
input int    InpMaxSlPoints          = 1000;
input int    InpDeviationPoints      = 10;
input int    InpMaxTickAgeSeconds    = 120;
//--- tester-only baseline (WebRequest is unavailable in Strategy Tester)
input int    InpTesterFastMA         = 10;
input int    InpTesterSlowMA         = 30;
input int    InpTesterSlPoints       = 200;
input int    InpTesterTpPoints       = 300;

CTrade   g_trade;
string   g_sym;
bool     g_tester = false;
string   g_processed[];
string   g_pendingReports[];
datetime g_lastHeartbeat = 0;
datetime g_lastAccount   = 0;
datetime g_lastBarSent   = 0;
int      g_srvOffset     = 0;
int      g_maFast = INVALID_HANDLE, g_maSlow = INVALID_HANDLE;
datetime g_testerLastBar = 0;
string   g_lastHttpError = "";
int      g_msgSeq        = 0;

//+------------------------------------------------------------------+
//| Utilities                                                        |
//+------------------------------------------------------------------+
double EffRisk()      { return MathMin(InpRiskPercent, HARD_MAX_RISK_PERCENT); }
double EffDailyLoss() { return MathMin(InpMaxDailyLossPercent, HARD_MAX_DAILY_LOSS_PERCENT); }
double EffDrawdown()  { return MathMin(InpMaxDrawdownPercent, HARD_MAX_DRAWDOWN_PERCENT); }
int    EffMaxPos()    { return (int)MathMin(InpMaxOpenPositions, HARD_MAX_OPEN_POSITIONS); }
int    EffMaxSpread() { return (int)MathMin(InpMaxSpreadPoints, HARD_MAX_SPREAD_POINTS); }

string JEsc(string s)
  {
   StringReplace(s, "\\", "\\\\");
   StringReplace(s, "\"", "\\\"");
   StringReplace(s, "\n", " ");
   StringReplace(s, "\r", " ");
   StringReplace(s, "\t", " ");
   for(int i = 0; i < StringLen(s); i++)
      if(StringGetCharacter(s, i) < 32)
         StringSetCharacter(s, i, ' ');
   return s;
  }
string JS(string k, string v)            { return "\"" + k + "\":\"" + JEsc(v) + "\""; }
string JD(string k, double v, int d = 5) { return "\"" + k + "\":" + DoubleToString(MathIsValidNumber(v) ? v : 0.0, d); }
string JI(string k, long v)              { return "\"" + k + "\":" + IntegerToString(v); }
string JB(string k, bool v)              { return "\"" + k + "\":" + (v ? "true" : "false"); }

string IsoUtc(datetime t)
  {
   string s = TimeToString(t, TIME_DATE | TIME_SECONDS);   // yyyy.mm.dd hh:mi:ss
   StringReplace(s, ".", "-");
   StringReplace(s, " ", "T");
   return s + "Z";
  }

void UpdateServerOffset()
  {
   datetime srv = TimeTradeServer();
   datetime gmt = TimeGMT();
   if(srv > 0 && gmt > 0)
      g_srvOffset = (int)(MathRound((double)(srv - gmt) / 900.0) * 900);
  }
datetime ToUtc(datetime serverTime) { return serverTime - g_srvOffset; }

// The Strategy Tester must never touch the live Common Files folder (latches, KILL file, signal registry,
// execution reports): in the tester, files live in the agent's private sandbox instead.
int FileScope() { return MQLInfoInteger(MQL_TESTER) != 0 ? 0 : FILE_COMMON; }

void LogEvent(string level, string evt, string msg)
  {
   string line = "{" + JS("ts", IsoUtc(TimeGMT())) + "," + JS("level", level) + "," + JS("event", evt) + "," + JS("msg", msg) + "}";
   Print(line);
   int h = FileOpen("ForexAITrader\\ea_log.jsonl", FILE_READ | FILE_WRITE | FILE_TXT | FileScope() | FILE_ANSI);
   if(h != INVALID_HANDLE)
     {
      FileSeek(h, 0, SEEK_END);
      FileWriteString(h, line + "\n");
      FileClose(h);
     }
  }

// Account info is only trusted once the terminal has fully synchronized the account
// (a failed read of ACCOUNT_TRADE_MODE returns 0 == ACCOUNT_TRADE_MODE_DEMO, so it must never default to DEMO).
bool AccountSynced()
  {
   ResetLastError();
   long login = AccountInfoInteger(ACCOUNT_LOGIN);
   if(GetLastError() != 0 || login <= 0)
      return false;
   if(!TerminalInfoInteger(TERMINAL_CONNECTED))
      return false;
   return AccountInfoString(ACCOUNT_CURRENCY) != "" && AccountInfoDouble(ACCOUNT_BALANCE) > 0.0;
  }

string TradeModeStr()
  {
   if(!AccountSynced())
      return "UNKNOWN";
   ResetLastError();
   long m = AccountInfoInteger(ACCOUNT_TRADE_MODE);
   if(GetLastError() != 0)
      return "UNKNOWN";
   if(m == ACCOUNT_TRADE_MODE_DEMO)
      return "DEMO";
   if(m == ACCOUNT_TRADE_MODE_CONTEST)
      return "CONTEST";
   return "REAL";
  }
bool IsDemo() { return TradeModeStr() == "DEMO"; }

//+------------------------------------------------------------------+
//| Persistent risk state (terminal global variables survive restart)|
//+------------------------------------------------------------------+
string GVName(string suffix) { return "FAT_" + IntegerToString(AccountInfoInteger(ACCOUNT_LOGIN)) + "_" + suffix; }

bool KillSwitchActive()
  {
   if(InpKillSwitch)
      return true;
   if(GlobalVariableCheck("FAT_KILL") && GlobalVariableGet("FAT_KILL") != 0.0)
      return true;
   if(FileIsExist("ForexAITrader\\KILL", FileScope()))
      return true;
   if(AccountInfoInteger(ACCOUNT_LOGIN) > 0 && GlobalVariableCheck(GVName("DDKILL")) && GlobalVariableGet(GVName("DDKILL")) != 0.0)
      return true;
   if(AccountInfoInteger(ACCOUNT_LOGIN) > 0 && FileIsExist(LatchFile("DDKILL"), FileScope()))
      return true;
   return false;
  }

// One-time smoke test, enforced by the EA itself: latched per login after the first successful open.
// Re-run only deliberately: delete global variable FAT_<login>_SMOKE_DONE (Tools > Global Variables, F3).
// Latches are mirrored to files in Common Files because terminal global variables expire after 4 weeks unused.
string LatchFile(string name) { return "ForexAITrader\\latch_" + IntegerToString(AccountInfoInteger(ACCOUNT_LOGIN)) + "_" + name; }
void WriteLatchFile(string name)
  {
   int h = FileOpen(LatchFile(name), FILE_WRITE | FILE_TXT | FileScope() | FILE_ANSI);
   if(h != INVALID_HANDLE)
     {
      FileWriteString(h, IsoUtc(TimeGMT()) + "\n");
      FileClose(h);
     }
  }
bool SmokeDone()
  {
   return (GlobalVariableCheck(GVName("SMOKE_DONE")) && GlobalVariableGet(GVName("SMOKE_DONE")) != 0.0) ||
          FileIsExist(LatchFile("SMOKE_DONE"), FileScope());
  }
void LatchSmokeDone()
  {
   GlobalVariableSet(GVName("SMOKE_DONE"), (double)TimeGMT());
   GlobalVariablesFlush();
   WriteLatchFile("SMOKE_DONE");
  }

void UpdateRiskState(double &dailyLossPct, double &drawdownPct)
  {
   dailyLossPct = 0.0;
   drawdownPct = 0.0;
   if(AccountInfoInteger(ACCOUNT_LOGIN) <= 0)
      return;
   double eq = AccountInfoDouble(ACCOUNT_EQUITY);
   if(eq <= 0)
      return;
   double today = (double)((long)TimeTradeServer() / 86400);
   if(!GlobalVariableCheck(GVName("DAY")) || GlobalVariableGet(GVName("DAY")) != today)
     {
      GlobalVariableSet(GVName("DAY"), today);
      GlobalVariableSet(GVName("DAYEQ"), eq);
      GlobalVariablesFlush();
     }
   double dayEq = GlobalVariableGet(GVName("DAYEQ"));
   if(!GlobalVariableCheck(GVName("PEAK")) || GlobalVariableGet(GVName("PEAK")) < eq)
     {
      GlobalVariableSet(GVName("PEAK"), eq);
      GlobalVariablesFlush();
     }
   double peak = GlobalVariableGet(GVName("PEAK"));
   if(dayEq > 0)
      dailyLossPct = MathMax(0.0, (dayEq - eq) / dayEq * 100.0);
   if(peak > 0)
      drawdownPct = MathMax(0.0, (peak - eq) / peak * 100.0);
   if(drawdownPct >= EffDrawdown() && !(GlobalVariableCheck(GVName("DDKILL")) && GlobalVariableGet(GVName("DDKILL")) != 0.0))
     {
      GlobalVariableSet(GVName("DDKILL"), 1.0);   // latched: a restart does NOT reset it
      GlobalVariablesFlush();
      WriteLatchFile("DDKILL");
      LogEvent("CRITICAL", "drawdown_kill", "total drawdown limit reached, trading latched off");
     }
  }

//+------------------------------------------------------------------+
//| Processed signal registry (duplicate prevention, persisted)      |
//+------------------------------------------------------------------+
void LoadProcessed()
  {
   ArrayResize(g_processed, 0);
   int h = FileOpen("ForexAITrader\\processed_signals.txt", FILE_READ | FILE_TXT | FileScope() | FILE_ANSI);
   if(h == INVALID_HANDLE)
      return;
   while(!FileIsEnding(h))
     {
      string id = FileReadString(h);
      if(StringLen(id) > 0)
        {
         int n = ArraySize(g_processed);
         ArrayResize(g_processed, n + 1);
         g_processed[n] = id;
        }
     }
   FileClose(h);
  }
bool IsProcessed(string id)
  {
   for(int i = 0; i < ArraySize(g_processed); i++)
      if(g_processed[i] == id)
         return true;
   return false;
  }
void MarkProcessed(string id)
  {
   int n = ArraySize(g_processed);
   ArrayResize(g_processed, n + 1);
   g_processed[n] = id;
   int h = FileOpen("ForexAITrader\\processed_signals.txt", FILE_READ | FILE_WRITE | FILE_TXT | FileScope() | FILE_ANSI);
   if(h != INVALID_HANDLE)
     {
      FileSeek(h, 0, SEEK_END);
      FileWriteString(h, id + "\n");
      FileClose(h);
     }
  }

//+------------------------------------------------------------------+
//| HTTP transport (replaceable)                                     |
//+------------------------------------------------------------------+
// File transport: atomic write (tmp + move) into bridge\out; signals are read from bridge\in.
int FileTransport(string method, string path, string body, string &response)
  {
   response = "";
   if(method == "GET")
     {
      if(StringFind(path, "/signals") != 0)
         return 404;
      string fn = "ForexAITrader\\bridge\\in\\signals_" + g_sym + ".json";
      if(!FileIsExist(fn, FileScope()))
         return 404;
      int h = FileOpen(fn, FILE_READ | FILE_TXT | FileScope() | FILE_ANSI | FILE_SHARE_READ | FILE_SHARE_WRITE);
      if(h == INVALID_HANDLE)
         return -1;
      while(!FileIsEnding(h))
         response += FileReadString(h);
      FileClose(h);
      if(JGet(response, "token") != InpApiToken)
        {
         if(g_lastHttpError != "bad signal token")
            LogEvent("ERROR", "bridge", "signals file has invalid token; ignored");
         g_lastHttpError = "bad signal token";
         response = "";
         return 401;
        }
      return 200;
     }
   g_msgSeq++;
   string name = StringFormat("%I64d_%s_%I64d_%08d", (long)TimeGMT(), g_sym, ChartID(), g_msgSeq % 100000000);
   string tmp = "ForexAITrader\\bridge\\out\\" + name + ".tmp";
   string dst = "ForexAITrader\\bridge\\out\\" + name + ".json";
   string msg = "{" + JS("type", path) + "," + JS("token", InpApiToken) + ",\"body\":" + body + "}";
   int h2 = FileOpen(tmp, FILE_WRITE | FILE_TXT | FileScope() | FILE_ANSI);
   if(h2 == INVALID_HANDLE)
     {
      string e = "bridge file open failed, error " + IntegerToString(GetLastError());
      if(e != g_lastHttpError)
         LogEvent("ERROR", "bridge", e);
      g_lastHttpError = e;
      return -1;
     }
   FileWriteString(h2, msg);
   FileClose(h2);
   if(!FileMove(tmp, FileScope(), dst, FileScope() | FILE_REWRITE))
     {
      LogEvent("ERROR", "bridge", "bridge file move failed, error " + IntegerToString(GetLastError()));
      return -1;
     }
   g_lastHttpError = "";
   return 200;
  }

// Transport abstraction: every bridge message goes through here.
int Http(string method, string path, string body, string &response)
  {
   response = "";
   if(g_tester)
      return -1;
   if(InpTransport == BRIDGE_FILE)
      return FileTransport(method, path, body, response);
   char data[];
   char result[];
   string resHeaders;
   string headers = "Content-Type: application/json\r\nX-Auth-Token: " + InpApiToken + "\r\n";
   if(StringLen(body) > 0)
     {
      StringToCharArray(body, data, 0, WHOLE_ARRAY, CP_UTF8);
      ArrayResize(data, ArraySize(data) - 1);   // drop trailing NUL
     }
   ResetLastError();
   int code = WebRequest(method, InpApiBase + path, headers, InpHttpTimeoutMs, data, result, resHeaders);
   if(code == -1)
     {
      int err = GetLastError();
      string e = "WebRequest " + path + " failed, error " + IntegerToString(err);
      if(err == 4014)
         e += " (add " + InpApiBase + " to Tools > Options > Expert Advisors > Allow WebRequest)";
      if(e != g_lastHttpError)
         LogEvent("ERROR", "http", e);
      g_lastHttpError = e;
      return -1;
     }
   g_lastHttpError = "";
   response = CharArrayToString(result, 0, WHOLE_ARRAY, CP_UTF8);
   return code;
  }

void QueueReport(string json)
  {
   int n = ArraySize(g_pendingReports);
   ArrayResize(g_pendingReports, n + 1);
   g_pendingReports[n] = json;
   int h = FileOpen("ForexAITrader\\execution_reports.jsonl", FILE_READ | FILE_WRITE | FILE_TXT | FileScope() | FILE_ANSI);
   if(h != INVALID_HANDLE)
     {
      FileSeek(h, 0, SEEK_END);
      FileWriteString(h, json + "\n");
      FileClose(h);
     }
   FlushReports();
  }
void FlushReports()
  {
   string keep[];
   for(int i = 0; i < ArraySize(g_pendingReports); i++)
     {
      string resp;
      int code = Http("POST", "/execution-report", g_pendingReports[i], resp);
      if(code < 200 || code >= 300)
        {
         int n = ArraySize(keep);
         ArrayResize(keep, n + 1);
         keep[n] = g_pendingReports[i];
        }
     }
   ArrayResize(g_pendingReports, ArraySize(keep));
   for(int j = 0; j < ArraySize(keep); j++)
      g_pendingReports[j] = keep[j];
  }

void Report(string signalId, string phase, string status, uint retcode, ulong ticket, long positionId,
            string side, double volume, double price, double sl, double tp, double profit, string message)
  {
   int dg = (int)SymbolInfoInteger(g_sym, SYMBOL_DIGITS);
   string rid = signalId + "-" + phase;
   if(status != "OK")
      rid += "-" + status + "-" + IntegerToString((long)TimeGMT()) + "-" + IntegerToString(GetTickCount() % 100000);
   string j = "{" + JS("report_id", rid) + "," + JS("signal_id", signalId) + "," +
              JS("phase", phase) + "," + JS("status", status) + "," + JI("retcode", retcode) + "," +
              JI("ticket", (long)ticket) + "," + JI("position_id", positionId) + "," + JS("symbol", g_sym) + "," +
              JS("side", side) + "," + JD("volume", volume, 2) + "," + JD("price", price, dg) + "," +
              JD("sl", sl, dg) + "," + JD("tp", tp, dg) + "," + JD("profit", profit, 2) + "," +
              JS("message", message) + "," + JS("server_time", IsoUtc(TimeGMT())) + "}";
   LogEvent(status == "OK" ? "INFO" : "WARN", "execution_" + phase, j);
   QueueReport(j);
  }

//+------------------------------------------------------------------+
//| Market helpers                                                   |
//+------------------------------------------------------------------+
bool IsMarketOpen(string sym)
  {
   if(SymbolInfoInteger(sym, SYMBOL_TRADE_MODE) != SYMBOL_TRADE_MODE_FULL)
      return false;
   datetime now = TimeTradeServer();
   MqlDateTime dt;
   TimeToStruct(now, dt);
   long secs = dt.hour * 3600 + dt.min * 60 + dt.sec;
   datetime from, to;
   bool inSession = false;
   for(uint i = 0; i < 10; i++)
     {
      if(!SymbolInfoSessionTrade(sym, (ENUM_DAY_OF_WEEK)dt.day_of_week, i, from, to))
         break;
      if(secs >= (long)from && secs < (long)to)
        {
         inSession = true;
         break;
        }
     }
   if(!inSession)
      return false;
   MqlTick tick;
   if(!SymbolInfoTick(sym, tick))
      return false;
   return (now - tick.time) <= InpMaxTickAgeSeconds;
  }

int OwnPositions()
  {
   int n = 0;
   for(int i = PositionsTotal() - 1; i >= 0; i--)
     {
      ulong t = PositionGetTicket(i);
      if(t > 0 && PositionGetInteger(POSITION_MAGIC) == InpMagic)
         n++;
     }
   return n;
  }

ulong FindOwnPosition(long positionId, string comment)
  {
   for(int i = PositionsTotal() - 1; i >= 0; i--)
     {
      ulong t = PositionGetTicket(i);
      if(t == 0 || PositionGetInteger(POSITION_MAGIC) != InpMagic)
         continue;
      if((positionId > 0 && PositionGetInteger(POSITION_IDENTIFIER) == positionId) ||
         (StringLen(comment) > 0 && PositionGetString(POSITION_COMMENT) == comment))
         return t;
     }
   return 0;
  }

double VolumeForRisk(string sym, int slPoints, string &why)
  {
   double eq      = AccountInfoDouble(ACCOUNT_EQUITY);
   double point   = SymbolInfoDouble(sym, SYMBOL_POINT);
   double tSize   = SymbolInfoDouble(sym, SYMBOL_TRADE_TICK_SIZE);
   double tValue  = SymbolInfoDouble(sym, SYMBOL_TRADE_TICK_VALUE_LOSS);
   if(tValue <= 0)
      tValue = SymbolInfoDouble(sym, SYMBOL_TRADE_TICK_VALUE);
   double vMin = SymbolInfoDouble(sym, SYMBOL_VOLUME_MIN);
   double vMax = SymbolInfoDouble(sym, SYMBOL_VOLUME_MAX);
   double vStep = SymbolInfoDouble(sym, SYMBOL_VOLUME_STEP);
   if(eq <= 0 || point <= 0 || tSize <= 0 || tValue <= 0 || vStep <= 0 || slPoints <= 0)
     {
      why = "invalid sizing inputs";
      return 0.0;
     }
   double riskMoney = eq * EffRisk() / 100.0;
   double lossPerLot = (slPoints * point / tSize) * tValue;
   double raw = riskMoney / lossPerLot;
   double vol = MathFloor(raw / vStep + 1e-9) * vStep;
   vol = MathMin(vol, vMax);
   if(vol < vMin - 1e-12)
     {
      why = "minimum volume " + DoubleToString(vMin, 2) + " exceeds risk budget (max " + DoubleToString(raw, 4) + " lots)";
      return 0.0;
     }
   int stepDigits = (int)MathMax(0, MathCeil(-MathLog10(vStep) - 1e-9));
   return NormalizeDouble(vol, stepDigits);
  }

//+------------------------------------------------------------------+
//| Pre-trade checks: every check must pass                          |
//+------------------------------------------------------------------+
bool PreTradeChecks(string action, int slPoints, int tpPoints, double &volume, string &why)
  {
   volume = 0.0;
   if(!IsDemo())                                              { why = "account is not a verified DEMO account"; return false; }
   if(KillSwitchActive())                                     { why = "kill switch active"; return false; }
   if(!TerminalInfoInteger(TERMINAL_CONNECTED))               { why = "terminal not connected"; return false; }
   if(!TerminalInfoInteger(TERMINAL_TRADE_ALLOWED))           { why = "AutoTrading disabled in terminal"; return false; }
   if(!MQLInfoInteger(MQL_TRADE_ALLOWED))                     { why = "EA live trading not allowed"; return false; }
   if(!AccountInfoInteger(ACCOUNT_TRADE_ALLOWED))             { why = "account trading not allowed"; return false; }
   if(!AccountInfoInteger(ACCOUNT_TRADE_EXPERT))              { why = "expert trading not allowed for account"; return false; }
   if(action != "BUY" && action != "SELL")                    { why = "unsupported action " + action; return false; }
   if(!IsMarketOpen(g_sym))                                   { why = "market closed or no fresh ticks"; return false; }
   int spread = (int)SymbolInfoInteger(g_sym, SYMBOL_SPREAD);
   if(spread > EffMaxSpread())                                { why = "spread " + IntegerToString(spread) + " too high"; return false; }
   if(slPoints < InpMinSlPoints || slPoints > InpMaxSlPoints) { why = "stop loss distance out of bounds"; return false; }
   if(tpPoints <= 0)                                          { why = "take profit required"; return false; }
   int stopsLevel = (int)SymbolInfoInteger(g_sym, SYMBOL_TRADE_STOPS_LEVEL);
   if(slPoints <= stopsLevel || tpPoints <= stopsLevel)       { why = "SL/TP inside broker stops level"; return false; }
   double dl, dd;
   UpdateRiskState(dl, dd);
   if(dl >= EffDailyLoss())                                   { why = "daily loss limit reached"; return false; }
   if(dd >= EffDrawdown())                                    { why = "total drawdown limit reached"; return false; }
   if(OwnPositions() >= EffMaxPos())                          { why = "max open positions reached"; return false; }
   if(AccountInfoInteger(ACCOUNT_MARGIN_MODE) != ACCOUNT_MARGIN_MODE_RETAIL_HEDGING && PositionSelect(g_sym))
                                                              { why = "netting account with existing position on symbol"; return false; }
   volume = VolumeForRisk(g_sym, slPoints, why);
   if(volume <= 0)
      return false;
   MqlTick tick;
   if(!SymbolInfoTick(g_sym, tick))                           { why = "no tick"; return false; }
   double margin = 0.0;
   ENUM_ORDER_TYPE ot = action == "BUY" ? ORDER_TYPE_BUY : ORDER_TYPE_SELL;
   if(!OrderCalcMargin(ot, g_sym, volume, action == "BUY" ? tick.ask : tick.bid, margin))
                                                              { why = "margin calculation failed"; return false; }
   double eq = AccountInfoDouble(ACCOUNT_EQUITY);
   double freeAfter = AccountInfoDouble(ACCOUNT_MARGIN_FREE) - margin;
   if(freeAfter < eq * InpMinFreeMarginPercent / 100.0)       { why = "insufficient free margin"; return false; }
   return true;
  }

//+------------------------------------------------------------------+
//| Order lifecycle                                                  |
//+------------------------------------------------------------------+
// Close and verify the position is gone. Latches the kill switch if it cannot be closed.
bool CloseVerified(ulong ticket)
  {
   g_trade.PositionClose(ticket, InpDeviationPoints);
   for(int i = 0; i < 20; i++)
     {
      if(!PositionSelectByTicket(ticket))
         return true;
      Sleep(250);
     }
   GlobalVariableSet("FAT_KILL", 1.0);
   GlobalVariablesFlush();
   LogEvent("CRITICAL", "close_failed", "could not close position " + IntegerToString((long)ticket) + "; kill switch FAT_KILL latched");
   return false;
  }

bool OpenPosition(string signalId, string action, int slPoints, int tpPoints, double volume, string comment, ulong &posTicket)
  {
   posTicket = 0;
   MqlTick tick;
   SymbolInfoTick(g_sym, tick);
   double point = SymbolInfoDouble(g_sym, SYMBOL_POINT);
   int dg = (int)SymbolInfoInteger(g_sym, SYMBOL_DIGITS);
   bool buy = action == "BUY";
   double price = buy ? tick.ask : tick.bid;
   double sl = NormalizeDouble(buy ? price - slPoints * point : price + slPoints * point, dg);
   double tp = NormalizeDouble(buy ? price + tpPoints * point : price - tpPoints * point, dg);
   bool sent = buy ? g_trade.Buy(volume, g_sym, price, sl, tp, comment) : g_trade.Sell(volume, g_sym, price, sl, tp, comment);
   uint rc = g_trade.ResultRetcode();
   ulong order = g_trade.ResultOrder();
   // Never assume failure on an ambiguous response: reconcile with broker state first.
   for(int i = 0; i < 20 && posTicket == 0; i++)
     {
      posTicket = FindOwnPosition((long)order, comment);
      if(posTicket == 0)
         Sleep(250);
     }
   if(posTicket == 0)
     {
      Report(signalId, "OPEN", "FAILED", rc, order, 0, action, volume, price, sl, tp, 0,
             "order not confirmed: " + g_trade.ResultRetcodeDescription() + (sent ? "" : " (send returned false)"));
      return false;
     }
   PositionSelectByTicket(posTicket);
   double aSl = PositionGetDouble(POSITION_SL);
   double aTp = PositionGetDouble(POSITION_TP);
   double aPrice = PositionGetDouble(POSITION_PRICE_OPEN);
   double aVol = PositionGetDouble(POSITION_VOLUME);
   long posId = PositionGetInteger(POSITION_IDENTIFIER);
   if(aSl <= 0 || aTp <= 0)
     {
      // Protection missing: restore it immediately or close the position.
      if(!g_trade.PositionModify(posTicket, sl, tp))
        {
         bool c = CloseVerified(posTicket);
         Report(signalId, "OPEN", "FAILED", rc, order, posId, action, aVol, aPrice, aSl, aTp, 0,
                c ? "position opened without protection and could not be protected; closed"
                  : "position opened without protection; protection AND close failed; kill switch latched");
         return false;
        }
      PositionSelectByTicket(posTicket);
      aSl = PositionGetDouble(POSITION_SL);
      aTp = PositionGetDouble(POSITION_TP);
     }
   Report(signalId, "OPEN", "OK", rc, order, posId, action, aVol, aPrice, aSl, aTp, 0,
          "opened; server-side SL/TP verified; requested_volume=" + DoubleToString(volume, 2));
   return true;
  }

bool ClosePosition(string signalId, ulong posTicket, string side)
  {
   if(!PositionSelectByTicket(posTicket))
     {
      Report(signalId, "CLOSE", "FAILED", 0, posTicket, 0, side, 0, 0, 0, 0, 0, "position not found before close");
      return false;
     }
   long posId = PositionGetInteger(POSITION_IDENTIFIER);
   double vol = PositionGetDouble(POSITION_VOLUME);
   g_trade.PositionClose(posTicket, InpDeviationPoints);
   uint rc = g_trade.ResultRetcode();
   bool closed = false;
   for(int i = 0; i < 20 && !closed; i++)
     {
      closed = !PositionSelectByTicket(posTicket);
      if(!closed)
         Sleep(250);
     }
   if(!closed)
     {
      Report(signalId, "CLOSE", "FAILED", rc, posTicket, posId, side, vol, 0, 0, 0, 0,
             "close not confirmed: " + g_trade.ResultRetcodeDescription());
      return false;
     }
   double price = 0, profit = 0;
   if(HistorySelectByPosition(posId))
     {
      for(int d = HistoryDealsTotal() - 1; d >= 0; d--)
        {
         ulong dt = HistoryDealGetTicket(d);
         profit += HistoryDealGetDouble(dt, DEAL_PROFIT) + HistoryDealGetDouble(dt, DEAL_SWAP) + HistoryDealGetDouble(dt, DEAL_COMMISSION);
         if(HistoryDealGetInteger(dt, DEAL_ENTRY) == DEAL_ENTRY_OUT && price == 0)
            price = HistoryDealGetDouble(dt, DEAL_PRICE);
        }
     }
   Report(signalId, "CLOSE", "OK", rc, posTicket, posId, side, vol, price, 0, 0, profit, "closed and verified absent from open positions");
   return true;
  }

// Close own smoke-test positions that outlived the hold (e.g. EA restarted during the hold).
datetime g_lastWatchdog = 0;
void SmokeWatchdog()
  {
   if(TimeGMT() - g_lastWatchdog < 60)
      return;
   g_lastWatchdog = TimeGMT();
   for(int i = PositionsTotal() - 1; i >= 0; i--)
     {
      ulong t = PositionGetTicket(i);
      if(t == 0 || PositionGetInteger(POSITION_MAGIC) != InpMagic || PositionGetString(POSITION_SYMBOL) != g_sym)
         continue;
      string c = PositionGetString(POSITION_COMMENT);
      if(StringFind(c, "FAT-SMK-") != 0)
         continue;
      if(TimeTradeServer() - (datetime)PositionGetInteger(POSITION_TIME) < HARD_MAX_SMOKE_HOLD_SECONDS + 30)
         continue;
      string side = PositionGetInteger(POSITION_TYPE) == POSITION_TYPE_BUY ? "BUY" : "SELL";
      LogEvent("WARN", "smoke_watchdog", "closing stale smoke position " + IntegerToString((long)t));
      ClosePosition(StringSubstr(c, 8), t, side);
     }
  }

// Re-send the most recent execution reports after a restart (Python de-duplicates by report_id).
void ReplayReports()
  {
   int h = FileOpen("ForexAITrader\\execution_reports.jsonl", FILE_READ | FILE_TXT | FileScope() | FILE_ANSI);
   if(h == INVALID_HANDLE)
      return;
   string lines[];
   while(!FileIsEnding(h))
     {
      string l = FileReadString(h);
      if(StringLen(l) < 2)
         continue;
      int n = ArraySize(lines);
      ArrayResize(lines, n + 1);
      lines[n] = l;
     }
   FileClose(h);
   int start = MathMax(0, ArraySize(lines) - 50);
   for(int i = start; i < ArraySize(lines); i++)
     {
      int n = ArraySize(g_pendingReports);
      ArrayResize(g_pendingReports, n + 1);
      g_pendingReports[n] = lines[i];
     }
  }

void EnsureProtection()
  {
   double point = SymbolInfoDouble(g_sym, SYMBOL_POINT);
   int dg = (int)SymbolInfoInteger(g_sym, SYMBOL_DIGITS);
   for(int i = PositionsTotal() - 1; i >= 0; i--)
     {
      ulong t = PositionGetTicket(i);
      if(t == 0 || PositionGetInteger(POSITION_MAGIC) != InpMagic || PositionGetString(POSITION_SYMBOL) != g_sym)
         continue;
      if(PositionGetDouble(POSITION_SL) > 0)
         continue;
      bool buy = PositionGetInteger(POSITION_TYPE) == POSITION_TYPE_BUY;
      double op = PositionGetDouble(POSITION_PRICE_OPEN);
      double sl = NormalizeDouble(buy ? op - InpMaxSlPoints * point : op + InpMaxSlPoints * point, dg);
      double tp = PositionGetDouble(POSITION_TP);
      if(!g_trade.PositionModify(t, sl, tp))
        {
         LogEvent("CRITICAL", "protect", "unprotected own position " + IntegerToString((long)t) + " could not be protected; closing");
         CloseVerified(t);
        }
      else
         LogEvent("WARN", "protect", "restored stop loss on own position " + IntegerToString((long)t));
     }
  }

//+------------------------------------------------------------------+
//| JSON (flat objects only - the Python side guarantees this shape) |
//+------------------------------------------------------------------+
string JGet(const string obj, const string key)
  {
   string pat = "\"" + key + "\":";
   int p = StringFind(obj, pat);
   if(p < 0)
      return "";
   p += StringLen(pat);
   int n = StringLen(obj);
   while(p < n && StringGetCharacter(obj, p) == ' ')
      p++;
   if(p < n && StringGetCharacter(obj, p) == '"')
     {
      int e = StringFind(obj, "\"", p + 1);
      return e < 0 ? "" : StringSubstr(obj, p + 1, e - p - 1);
     }
   int e2 = p;
   while(e2 < n)
     {
      ushort c = StringGetCharacter(obj, e2);
      if(c == ',' || c == '}')
         break;
      e2++;
     }
   return StringSubstr(obj, p, e2 - p);
  }

void ProcessSignal(const string obj)
  {
   string id      = JGet(obj, "signal_id");
   string action  = JGet(obj, "action");
   string kind    = JGet(obj, "kind");
   string sym     = JGet(obj, "symbol");
   string comment = JGet(obj, "comment");
   int    slp     = (int)StringToInteger(JGet(obj, "sl_points"));
   int    tpp     = (int)StringToInteger(JGet(obj, "tp_points"));
   int    hold    = (int)StringToInteger(JGet(obj, "hold_seconds"));
   long   expires = StringToInteger(JGet(obj, "expires_ts"));
   if(StringLen(id) == 0 || IsProcessed(id))
      return;
   MarkProcessed(id);   // at-most-once: persisted BEFORE any order is sent
   if(sym != g_sym)                                  { Report(id, "REJECT", "REJECTED", 0, 0, 0, action, 0, 0, 0, 0, 0, "symbol mismatch"); return; }
   if((long)TimeGMT() > expires)                     { Report(id, "REJECT", "REJECTED", 0, 0, 0, action, 0, 0, 0, 0, 0, "signal expired"); return; }
   if((long)TimeGMT() > expires - 5)                 { Report(id, "REJECT", "REJECTED", 0, 0, 0, action, 0, 0, 0, 0, 0, "signal too close to expiry"); return; }
   if(kind == "SMOKE_TEST" && SmokeDone())           { Report(id, "REJECT", "REJECTED", 0, 0, 0, action, 0, 0, 0, 0, 0, "smoke test already done for this login (EA latch)"); return; }
   if(kind == "SMOKE_TEST" && !InpAllowSmokeTest)    { Report(id, "REJECT", "REJECTED", 0, 0, 0, action, 0, 0, 0, 0, 0, "smoke test not allowed by EA"); return; }
   if(kind == "STRATEGY" && !InpAllowStrategyTrading){ Report(id, "REJECT", "REJECTED", 0, 0, 0, action, 0, 0, 0, 0, 0, "strategy trading not allowed by EA"); return; }
   if(kind != "SMOKE_TEST" && kind != "STRATEGY")    { Report(id, "REJECT", "REJECTED", 0, 0, 0, action, 0, 0, 0, 0, 0, "unknown signal kind"); return; }
   if(FindOwnPosition(0, comment) > 0)               { Report(id, "REJECT", "REJECTED", 0, 0, 0, action, 0, 0, 0, 0, 0, "duplicate: position already exists"); return; }
   double vol;
   string why;
   if(!PreTradeChecks(action, slp, tpp, vol, why))
     {
      Report(id, "REJECT", "REJECTED", 0, 0, 0, action, vol, 0, 0, 0, 0, why);
      return;
     }
   ulong pos;
   if(kind == "SMOKE_TEST")
      LatchSmokeDone();   // latched before sending: at most one smoke order per login, even on ambiguous results
   if(!OpenPosition(id, action, slp, tpp, vol, comment, pos))
      return;
   if(kind == "SMOKE_TEST")
     {
      Sleep(1000 * (int)MathMax(1, MathMin(hold, HARD_MAX_SMOKE_HOLD_SECONDS)));
      ClosePosition(id, pos, action);
     }
  }

void PollSignals()
  {
   string resp;
   int code = Http("GET", "/signals?symbol=" + g_sym, "", resp);
   if(code != 200)
      return;
   int a = StringFind(resp, "\"signals\":[");
   if(a < 0)
      return;
   a += StringLen("\"signals\":[");
   int b = StringFind(resp, "]", a);
   if(b < 0)
      return;
   string arr = StringSubstr(resp, a, b - a);
   int p = 0;
   while(true)
     {
      int s = StringFind(arr, "{", p);
      if(s < 0)
         break;
      int e = StringFind(arr, "}", s);
      if(e < 0)
         break;
      ProcessSignal(StringSubstr(arr, s, e - s + 1));
      p = e + 1;
     }
  }

//+------------------------------------------------------------------+
//| Outbound state                                                   |
//+------------------------------------------------------------------+
void SendHeartbeat()
  {
   string j = "{" + JS("ea_id", "ForexAITrader-" + EA_VERSION) + "," + JS("server_time", IsoUtc(TimeGMT())) + "," +
              JI("terminal_build", TerminalInfoInteger(TERMINAL_BUILD)) + "," +
              JB("connected", TerminalInfoInteger(TERMINAL_CONNECTED) != 0) + "," +
              JB("logged_in", AccountInfoInteger(ACCOUNT_LOGIN) > 0) + "," +
              JB("terminal_trade_allowed", TerminalInfoInteger(TERMINAL_TRADE_ALLOWED) != 0) + "," +
              JB("mql_trade_allowed", MQLInfoInteger(MQL_TRADE_ALLOWED) != 0) + "," +
              JS("status", KillSwitchActive() ? "KILL_SWITCH" : "RUNNING") + "}";
   string r;
   Http("POST", "/heartbeat", j, r);
  }

void SendAccountState()
  {
   if(AccountInfoInteger(ACCOUNT_LOGIN) <= 0)
      return;
   double dl, dd;
   UpdateRiskState(dl, dd);
   string pos = "";
   for(int i = 0; i < PositionsTotal(); i++)
     {
      ulong t = PositionGetTicket(i);
      if(t == 0)
         continue;
      int dg = (int)SymbolInfoInteger(PositionGetString(POSITION_SYMBOL), SYMBOL_DIGITS);
      if(StringLen(pos) > 0)
         pos += ",";
      pos += "{" + JI("ticket", (long)t) + "," + JS("symbol", PositionGetString(POSITION_SYMBOL)) + "," +
             JS("side", PositionGetInteger(POSITION_TYPE) == POSITION_TYPE_BUY ? "BUY" : "SELL") + "," +
             JD("volume", PositionGetDouble(POSITION_VOLUME), 2) + "," + JD("price_open", PositionGetDouble(POSITION_PRICE_OPEN), dg) + "," +
             JD("sl", PositionGetDouble(POSITION_SL), dg) + "," + JD("tp", PositionGetDouble(POSITION_TP), dg) + "," +
             JD("profit", PositionGetDouble(POSITION_PROFIT), 2) + "," + JI("magic", PositionGetInteger(POSITION_MAGIC)) + "," +
             JS("comment", PositionGetString(POSITION_COMMENT)) + "," +
             JS("time", IsoUtc(ToUtc((datetime)PositionGetInteger(POSITION_TIME)))) + "}";
     }
   string j = "{" + JS("ea_id", "ForexAITrader-" + EA_VERSION) + "," + JI("login", AccountInfoInteger(ACCOUNT_LOGIN)) + "," +
              JS("server", AccountInfoString(ACCOUNT_SERVER)) + "," + JS("company", AccountInfoString(ACCOUNT_COMPANY)) + "," +
              JS("currency", AccountInfoString(ACCOUNT_CURRENCY)) + "," + JS("trade_mode", TradeModeStr()) + "," +
              JI("leverage", AccountInfoInteger(ACCOUNT_LEVERAGE)) + "," + JD("balance", AccountInfoDouble(ACCOUNT_BALANCE), 2) + "," +
              JD("equity", AccountInfoDouble(ACCOUNT_EQUITY), 2) + "," + JD("margin", AccountInfoDouble(ACCOUNT_MARGIN), 2) + "," +
              JD("margin_free", AccountInfoDouble(ACCOUNT_MARGIN_FREE), 2) + "," +
              JB("trade_allowed", AccountInfoInteger(ACCOUNT_TRADE_ALLOWED) != 0 && TerminalInfoInteger(TERMINAL_TRADE_ALLOWED) != 0) + "," +
              JB("ea_trading_enabled", MQLInfoInteger(MQL_TRADE_ALLOWED) != 0) + "," + JB("kill_switch", KillSwitchActive()) + "," +
              JD("daily_loss_percent", dl, 4) + "," + JD("drawdown_percent", dd, 4) + "," + "\"positions\":[" + pos + "]}";
   string r;
   Http("POST", "/account-state", j, r);
  }

void SendMarketData()
  {
   MqlTick tick;
   if(!SymbolInfoTick(g_sym, tick) || tick.bid <= 0)
      return;
   int dg = (int)SymbolInfoInteger(g_sym, SYMBOL_DIGITS);
   double tv = SymbolInfoDouble(g_sym, SYMBOL_TRADE_TICK_VALUE);
   string bars = "";
   datetime lastClosed = iTime(g_sym, InpTimeframe, 1);
   if(lastClosed != g_lastBarSent)
     {
      MqlRates rates[];
      ArraySetAsSeries(rates, false);
      int n = CopyRates(g_sym, InpTimeframe, 1, InpBarsToSend, rates);   // closed bars only, oldest first
      for(int i = 0; i < n; i++)
        {
         if(i > 0)
            bars += ",";
         bars += "{" + JS("t", IsoUtc(ToUtc(rates[i].time))) + "," + JD("o", rates[i].open, dg) + "," + JD("h", rates[i].high, dg) + "," +
                 JD("l", rates[i].low, dg) + "," + JD("c", rates[i].close, dg) + "," + JI("tv", rates[i].tick_volume) + "," +
                 JI("sp", rates[i].spread) + "}";
        }
     }
   string j = "{" + JS("ea_id", "ForexAITrader-" + EA_VERSION) + "," + JS("symbol", g_sym) + "," +
              JS("timeframe", StringSubstr(EnumToString(InpTimeframe), 7)) + "," + JS("server_time", IsoUtc(TimeGMT())) + "," +
              JS("tick_time", IsoUtc(ToUtc(tick.time))) + "," + JD("bid", tick.bid, dg) + "," + JD("ask", tick.ask, dg) + "," +
              JD("point", SymbolInfoDouble(g_sym, SYMBOL_POINT), 10) + "," + JI("digits", dg) + "," +
              JI("spread_points", SymbolInfoInteger(g_sym, SYMBOL_SPREAD)) + "," +
              JD("tick_size", SymbolInfoDouble(g_sym, SYMBOL_TRADE_TICK_SIZE), 10) + "," + JD("tick_value", tv > 0 ? tv : 1e-9, 10) + "," +
              JD("volume_min", SymbolInfoDouble(g_sym, SYMBOL_VOLUME_MIN), 4) + "," + JD("volume_max", SymbolInfoDouble(g_sym, SYMBOL_VOLUME_MAX), 4) + "," +
              JD("volume_step", SymbolInfoDouble(g_sym, SYMBOL_VOLUME_STEP), 4) + "," + JB("market_open", IsMarketOpen(g_sym)) + "," +
              JB("trade_allowed", SymbolInfoInteger(g_sym, SYMBOL_TRADE_MODE) == SYMBOL_TRADE_MODE_FULL) + "," +
              "\"bars\":[" + bars + "]}";
   string r;
   int code = Http("POST", "/market-data", j, r);
   if(code == 200 && StringLen(bars) > 0)
      g_lastBarSent = lastClosed;
  }

//+------------------------------------------------------------------+
//| Strategy Tester baseline (no WebRequest available in tester)     |
//+------------------------------------------------------------------+
void TesterTick()
  {
   datetime bt = iTime(g_sym, InpTimeframe, 0);
   if(bt == g_testerLastBar)
      return;
   g_testerLastBar = bt;
   double f[], s[];
   if(CopyBuffer(g_maFast, 0, 1, 2, f) != 2 || CopyBuffer(g_maSlow, 0, 1, 2, s) != 2)
      return;
   string action = "";
   if(f[0] <= s[0] && f[1] > s[1])
      action = "BUY";
   if(f[0] >= s[0] && f[1] < s[1])
      action = "SELL";
   if(action == "" || !InpAllowStrategyTrading)
      return;
   double vol;
   string why;
   string id = "T" + IntegerToString((long)bt);
   if(!PreTradeChecks(action, InpTesterSlPoints, InpTesterTpPoints, vol, why))
      return;
   ulong pos;
   OpenPosition(id, action, InpTesterSlPoints, InpTesterTpPoints, vol, "FAT-TST-" + IntegerToString((long)bt), pos);
  }

//+------------------------------------------------------------------+
//| Event handlers                                                   |
//+------------------------------------------------------------------+
int OnInit()
  {
   g_sym = _Symbol;
   g_tester = MQLInfoInteger(MQL_TESTER) != 0;
   g_trade.SetExpertMagicNumber(InpMagic);
   g_trade.SetDeviationInPoints(InpDeviationPoints);
   g_trade.SetTypeFillingBySymbol(g_sym);
   g_trade.SetAsyncMode(false);
   UpdateServerOffset();
   if(g_tester)
     {
      g_maFast = iMA(g_sym, InpTimeframe, InpTesterFastMA, 0, MODE_SMA, PRICE_CLOSE);
      g_maSlow = iMA(g_sym, InpTimeframe, InpTesterSlowMA, 0, MODE_SMA, PRICE_CLOSE);
      if(g_maFast == INVALID_HANDLE || g_maSlow == INVALID_HANDLE)
         return INIT_FAILED;
      return INIT_SUCCEEDED;
     }
   if(StringLen(InpApiToken) < 16)
     {
      LogEvent("ERROR", "init", "InpApiToken missing; load the ForexAITrader.set preset");
      return INIT_PARAMETERS_INCORRECT;
     }
   LoadProcessed();
   ReplayReports();
   EventSetTimer(MathMax(1, InpTimerSeconds));
   string acct = AccountInfoInteger(ACCOUNT_LOGIN) > 0 ? TradeModeStr() : "NOT_LOGGED_IN";
   LogEvent("INFO", "init", "EA " + EA_VERSION + " started on " + g_sym + ", account mode " + acct +
            (IsDemo() || AccountInfoInteger(ACCOUNT_LOGIN) <= 0 ? "" : " - TRADING BLOCKED (not demo)"));
   return INIT_SUCCEEDED;
  }

void OnDeinit(const int reason)
  {
   EventKillTimer();
   if(!g_tester)
      LogEvent("INFO", "deinit", "EA stopped, reason " + IntegerToString(reason));
  }

void OnTick()
  {
   if(g_tester)
      TesterTick();
  }

void OnTimer()
  {
   UpdateServerOffset();
   datetime now = TimeGMT();
   if(now - g_lastHeartbeat >= 10)
     {
      SendHeartbeat();
      g_lastHeartbeat = now;
     }
   if(now - g_lastAccount >= 4)
     {
      SendAccountState();
      g_lastAccount = now;
     }
   SendMarketData();
   FlushReports();
   if(IsDemo())
     {
      EnsureProtection();
      SmokeWatchdog();
      PollSignals();
     }
  }
//+------------------------------------------------------------------+
