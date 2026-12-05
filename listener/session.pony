use "files"
use "http_client"
use "json"
use "time"

primitive _Verify
  fun path(): String => "users/me"

primitive _Settings
  fun path(): String => "server_settings"

primitive _OpenQueue
  fun path(): String => "events"

primitive _Register
  fun path(): String => "register"

primitive _Poll
  fun path(): String => "events"

class val _History
  let event_id: I64
  let bot: I64
  let message_id: I64

  new val create(event_id': I64, message_id': I64, bot': I64) =>
    bot = bot'
    event_id = event_id'
    message_id = message_id'

  fun path(): String => "messages"

  fun target(): String =>
    let mid = message_id.string()
    let narrow: String = "[{\"operator\":\"with\",\"operand\":\"" + mid +
      "\"},{\"operator\":\"sender\",\"operand\":" + bot.string() + "}]"
    path() + "?" + QueryParams(
      [
        ("anchor", mid); ("include_anchor", "false"); ("num_before", "1")
        ("num_after", "0"); ("narrow", narrow)
      ])

type _Endpoint is
  (_Verify | _Settings | _OpenQueue | _Register | _Poll | _History)

actor _Session
  let _env: Env
  let _binding: (_ClaudeBinding | None)
  let _path: String
  let _auth: FileAuth
  let _monitor: Bool
  let _timers: Timers = Timers
  embed _backoff: _Backoff = _Backoff
  var _profile: (_Profile | None) = None
  var _id: (I64 | None) = None
  var _verify_user: Bool = true
  var _queue: (String | None) = None
  var _need_settings: Bool = true
  var _topics: Bool = false
  var _events: (Iterator[JSONValue] | None) = None
  var _history: (_History | None) = None
  var _cursor: I64 = -1

  new create(
    env: Env,
    path: String,
    monitor: Bool,
    binding: (_ClaudeBinding | None) = None)
  =>
    _binding = binding
    _env = env
    _auth = FileAuth(env.root)
    _path = path
    _monitor = monitor
    step()

  be step() =>
    if _changed() then return end
    let profile =
      match _profile
      | let p: _Profile => p
      else
        if _monitor and not _profile_exists() then
          _later(0.25)
          return
        end
        match \exhaustive\ _Profiles.load(_auth, _path)
        | let err: _Failure => _fail(err.message); return
        | let p: _Profile => _profile = p; p
        end
      end
    if not _verify_user and (_history is None) then
      match _drain(profile.site)
      | let failure: _Failure => _fail(failure.message); return
      end
    end
    var form: (String | None) = None
    let endpoint: _Endpoint =
      if _verify_user then
        _Verify
      elseif _need_settings then
        _Settings
      elseif (_queue is None) and _topics then
        _OpenQueue
      elseif _queue is None then
        form =
          String.from_array(FormEncoder(
            [
              ("event_types", "[\"message\"]"); ("fetch_event_types", "[]")
              ("apply_markdown", "true"); ("narrow", "[[\"is\",\"mentioned\"]]")
            ]))
        _Register
      else
        match _history
        | let h: _History => h
        else _Poll end
      end
    let target: String =
      match (endpoint, _queue)
      | (_OpenQueue, _) =>
        _OpenQueue.path() + "?" + QueryParams(
          [
            ("event_types", "[\"message\"]"); ("apply_markdown", "true")
            ("dont_block", "true")
          ])
      | (let h: _History, _) => h.target()
      | (_Poll, let q: String) =>
        _Poll.path() + "?" + QueryParams(
          [("queue_id", q); ("last_event_id", _cursor.string())])
      else endpoint.path() end
    let read_bad_request =
      match endpoint
      | _Poll | let h: _History => true
      else false end
    (let status, let body) = _Transport(profile, target, form, read_bad_request)
    if _changed() then return end
    match \exhaustive\ status
    | _Interrupted => _retry()
    | let failure: _Failure => _fail(failure.message)
    | 401 => _refresh(profile)
    | 429 => _retry(_RetryAfter(body))
    | 408 => _retry()
    | let code: I32 if (code >= 500) and (code < 600) => _retry()
    | let code: I32 if (code >= 200) and (code < 300) =>
      match JSONParser.parse(body)
      | let obj: JSONObject =>
        if not _TextIs(obj.get_or_else("result", None), "success") then
          _fail("Zulip returned an unsuccessful response.")
        else
          match _success(endpoint, obj, profile)
          | let err: _Failure => _fail(err.message)
          else step()
          end
        end
      | let err: JSONParseError => _fail("Zulip returned invalid JSON.")
      else _fail("Zulip returned an unsuccessful response.")
      end
    | let code: I32 =>
      match endpoint
      | let h: _History if code == 400 =>
        try
          let obj = JSONParser.parse(body) as JSONObject
          if _TextIs(obj("code")?, "BAD_NARROW") then
            _finish_history(h)
            step()
            return
          end
        end
      end
      if (code == 400) and (endpoint is _Poll) then
        match JSONParser.parse(body)
        | let obj: JSONObject =>
          if _TextIs(obj.get_or_else("code", None), "BAD_EVENT_QUEUE_ID") then
            let wait = _backoff.expired()
            _queue = None
            if wait == 0 then
              _Output.notice(
                "Zulip mention listener lost its event queue. " +
                "Check Zulip for missed messages.")
              step()
            else _later(wait) end
            return
          end
        end
      end
      _fail(
        "Zulip rejected " + endpoint.path() + " (HTTP " + code.string() + ").")
    end

  fun _profile_exists(): Bool =>
    try FileInfo(FilePath(_auth, Path.canonical(_path)?))?.file
    else false end

  fun ref _success(endpoint: _Endpoint, obj: JSONObject, profile: _Profile):
    (_Failure | None) =>
    try
      match \exhaustive\ endpoint
      | _Verify =>
        if obj("is_bot")? isnt true then
          return _Failure("Select the session bot's Zulip profile.")
        end
        let id =
          try _Number(obj("user_id")?, 1)?
          else return _Number.failure() end
        match _id
        | let prior: I64 if prior != id =>
          return _Failure(
            "The refreshed Zulip profile belongs to another user.")
        end
        _id = id
        _verify_user = false
      | _Settings =>
        _topics =
          match obj.get_or_else("zulip_feature_level", I64(0))
          | let level: I64 => level >= 371
          else return _Failure("Zulip returned an invalid feature level.") end
        _need_settings = false
      | _Register | _OpenQueue =>
        let q = obj("queue_id")? as String
        if q.size() == 0 then
          return _Failure("Zulip returned an invalid event queue.")
        end
        if endpoint is _OpenQueue then
          _events = (obj("events")? as JSONArray).values()
          _cursor = -1
        else
          _cursor =
            try _Number(obj("last_event_id")?, -1)?
            else return _Number.failure() end
        end
        _queue = q
        _Output.status("Listening for Zulip mentions.")
        if not _topics then
          _Output.status("Topic replies require Zulip 10.0 or later.")
        end
      | _Poll =>
        _events = (obj("events")? as JSONArray).values()
        _backoff.success()
      | let h: _History =>
        let messages = obj("messages")? as JSONArray
        if messages.size() > 0 then
          let prior = messages(0)? as JSONObject
          let prior_id = _Number(prior("id")?, 1)?
          if (messages.size() != 1) or (prior_id >= h.message_id) or
            (_Number(prior("sender_id")?, 1)? != h.bot)
          then
            return _Failure("Zulip returned an invalid topic history result.")
          end
          _Output.notice(
            "Zulip topic reply: " + profile.site + "/#narrow/id/" +
            h.message_id.string())
        end
        _finish_history(h)
      end
      None
    else
      _Failure("Zulip returned an incomplete event or response.")
    end

  fun ref _finish_history(h: _History) =>
    _cursor = h.event_id
    _history = None
    _backoff.success()

  fun ref _drain(site: String): (_Failure | None) =>
    match _events
    | let events: Iterator[JSONValue] =>
      try
        while events.has_next() do
          let event = events.next()? as JSONObject
          let eid =
            try _Number(event("id")?, 0)?
            else return _Number.failure() end
          if eid <= _cursor then continue end
          match _Notice(event, _id as I64, site, _topics)
          | let err: _Failure => return err
          | let line: String => _Output.notice(line)
          | let mid: I64 =>
            _history = _History(eid, mid, _id as I64)
            return None
          end
          _cursor = eid
        end
      else
        return _Failure("Zulip returned an incomplete event or response.")
      end
      _events = None
    end
    None

  fun ref _refresh(old: _Profile) =>
    match \exhaustive\ _Profiles.load(_auth, _path)
    | let err: _Failure => _fail(err.message)
    | let p: _Profile =>
      if (p.email != old.email) or (p.site != old.site) then
        _fail("The refreshed Zulip profile has a different identity.")
      elseif p.key == old.key then
        _fail("Zulip refused authentication. " +
          "Refresh enrollment and restart the listener.")
      else
        _profile = p
        _verify_user = true
        step()
      end
    end

  fun ref _retry(minimum: F64 = 0) =>
    if _backoff.first() then
      _Output.status("Zulip connection interrupted. Retrying.")
    end
    _later(_backoff.retry(minimum))

  fun _changed(): Bool =>
    match _binding
    | let b: _ClaudeBinding if @zml_bind_changed() != 0 =>
      _timers.dispose()
      b.select_session()
      true
    else false end

  be wait_again(seconds: F64) =>
    if not _changed() then _later(seconds) end

  fun _later(seconds: F64) =>
    if (_binding isnt None) and (seconds > 0.25) then
      _timers(Timer(recover iso _Wake(this, seconds - 0.25) end, 250_000_000))
      return
    end
    _timers(Timer(recover iso _Wake(this) end, (seconds * 1e9).u64()))

  fun _fail(message: String) =>
    _timers.dispose()
    match _binding
    | let b: _ClaudeBinding =>
      _Output.status(message)
      _Output.notice("Zulip mention listener stopped. " + message)
      b.wait_for_switch()
    else _Stop(_env, message, _monitor) end

class _Wake is TimerNotify
  let _session: _Session
  let _remaining: F64

  new iso create(session: _Session, remaining: F64 = 0) =>
    _session = session
    _remaining = remaining

  fun ref apply(timer: Timer, count: U64): Bool =>
    if _remaining > 0 then _session.wait_again(_remaining)
    else _session.step() end
    false

primitive _Number
  fun apply(value: JSONValue, minimum: I64): I64 ? =>
    let n = value as I64
    if n < minimum then error end
    n

  fun failure(): _Failure => _Failure("Zulip returned an invalid numeric ID.")

primitive _RetryAfter
  fun apply(body: String): F64 =>
    try
      let obj = JSONParser.parse(body) as JSONObject
      let seconds =
        match obj("retry-after")?
        | let n: I64 => n.f64()
        | let n: F64 => n
        else return 0 end
      if (seconds > 0) and (seconds <= 9_223_372_036) then return seconds end
    end
    0

primitive _Notice
  fun apply(event: JSONObject, id: I64, site: String, topics: Bool = false):
    (String | I64 | _Failure | None) =>
    try
      if not _TextIs(event("type")?, "message") then return None end
      let flags =
        try event("flags")? as JSONArray
        else return _Failure("Zulip returned invalid message flags.") end
      var mentioned = false
      var channel_mention = false
      for flag in flags.values() do
        if _TextIs(flag, "mentioned") then mentioned = true end
        if _TextIs(flag, "stream_wildcard_mentioned") then
          channel_mention = true
        end
      end
      if not (mentioned or topics) then return None end
      let message = event("message")? as JSONObject
      let sender =
        try _Number(message("sender_id")?, 1)?
        else return _Number.failure() end
      if sender == id then return None end
      let mid =
        try _Number(message("id")?, 1)?
        else return _Number.failure() end
      if topics and channel_mention and _TextIs(message("type")?, "stream")
      then
        return "Zulip mention: " + site + "/#narrow/id/" + mid.string()
      end
      if mentioned then
        if not _TextIs(message("content_type")?, "text/html") then
          return _Failure("Zulip returned an unrendered message.")
        end
        if _Mention(id)(message("content")? as String)? then
          return "Zulip mention: " + site + "/#narrow/id/" + mid.string()
        end
      end
      if topics and _TextIs(message("type")?, "stream") then return mid end
      None
    else
      _Failure("Zulip returned an incomplete event or response.")
    end

primitive _TextIs
  fun apply(value: JSONValue, text: String): Bool =>
    match value
    | let s: String => s == text
    else false end

actor _ClaudeBinding
  let _env: Env
  let _sessions: String
  let _timers: Timers = Timers

  new create(env: Env, sessions: String) =>
    _env = env
    _sessions = sessions
    select_session()

  be select_session() =>
    let digest = String.copy_cstring(@zml_bind_select())
    if digest.size() == 0 then wait_for_switch()
    else _Session(_env, _sessions + digest + "/zuliprc", true, this) end

  be wait_for_switch() =>
    _timers(Timer(recover iso _BindingWake(this) end, 250_000_000))

  be check() =>
    if @zml_bind_changed() != 0 then select_session()
    else wait_for_switch() end

class _BindingWake is TimerNotify
  let _binding: _ClaudeBinding

  new iso create(binding: _ClaudeBinding) => _binding = binding

  fun ref apply(timer: Timer, count: U64): Bool => _binding.check(); false
