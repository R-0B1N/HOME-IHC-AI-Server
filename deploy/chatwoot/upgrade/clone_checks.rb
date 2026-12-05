# Rehearsal checks, run ONLY inside the clone (aborts otherwise). Prints PASS/FAIL lines.
# The clone DB holds copies of production tokens, so no token is ever printed. Customer
# identifiers are masked (the Actions log of this repository is public).
require 'net/http'
require 'json'

host = ActiveRecord::Base.connection_db_config.configuration_hash[:host].to_s
abort "NOT THE CLONE (db host #{host})" unless host == 'cwclone-pg'

$fails = 0
def check(name, ok, info = '')
  $fails += 1 unless ok
  puts "CHECK #{ok ? 'PASS' : 'FAIL'} #{name} #{info}".strip
end

def mask(str)
  str.to_s.gsub(/\d{5,}/) { |d| "#{'*' * (d.size - 4)}#{d[-4..]}" }
end

def mask_payload(body)
  j = JSON.parse(body)
  walk = lambda do |v, key = nil|
    case v
    when Hash then v.to_h { |k, x| [k, walk.call(x, k)] }
    when Array then v.map { |x| walk.call(x, key) }
    when String then %w[body caption text].include?(key) ? '<text>' : mask(v)
    else v
    end
  end
  walk.call(j).to_json
rescue StandardError
  '<unparseable>'
end

http = Net::HTTP.new('localhost', 3000)
http.read_timeout = 60

# 1. /api version and services
begin
  j = JSON.parse(http.get('/api').body)
  check('api_version', j['version'] == '4.19.1' && j['queue_services'] == 'ok' && j['data_services'] == 'ok',
        "version=#{j['version']} queue_services=#{j['queue_services']} data_services=#{j['data_services']}")
rescue StandardError => e
  check('api_version', false, e.class.to_s)
end

# 2. 24h patch loaded and effective
loc = Conversations::MessageWindowService.instance_method(:can_reply?).source_location&.first.to_s
check('24h_patch_loaded', loc.end_with?('config/initializers/disable_24_hour_window.rb'), "source=#{loc}")

# 3. migrations complete
ctx = begin
  ActiveRecord::Base.connection_pool.migration_context
rescue StandardError
  ActiveRecord::Base.connection.migration_context
end
schema = ActiveRecord::Base.connection.select_value('select max(version) from schema_migrations').to_s
check('migrations_complete', !ctx.needs_migration? && schema == '20261019143116', "schema=#{schema} pending=#{ctx.needs_migration?}")

# 4. clone has no internet
begin
  Net::HTTP.start('graph.facebook.com', 443, use_ssl: true, open_timeout: 5, read_timeout: 5) { |h| h.head('/') }
  check('no_internet_from_clone', false, 'graph.facebook.com reachable')
rescue StandardError => e
  check('no_internet_from_clone', true, "blocked (#{e.class})")
end

# 5. sanitised
check('webhooks_neutralised', Webhook.count.zero? && AgentBotInbox.count.zero? && AutomationRule.where(active: true).count.zero?,
      "webhooks=#{Webhook.count} agent_bot_inboxes=#{AgentBotInbox.count} active_automations=#{AutomationRule.where(active: true).count}")

# API helpers (token stays inside this process)
admin = AccountUser.where(account_id: 1, role: :administrator).order(:id).first&.user
token = admin&.access_token&.token
check('clone_admin_token_found', token.present?)
api = lambda do |verb, path, body = nil|
  klass = { get: Net::HTTP::Get, post: Net::HTTP::Post, patch: Net::HTTP::Patch }[verb]
  r = klass.new(path, 'api_access_token' => token.to_s, 'Content-Type' => 'application/json')
  r.body = body.to_json if body
  http.request(r)
end

wa_convs = Conversation.joins(:inbox, :contact_inbox).where(inboxes: { channel_type: 'Channel::Whatsapp' })
phone_conv = Conversation.find_by(inbox_id: 4, display_id: 330) ||
             wa_convs.where(inbox_id: 4).where('contact_inboxes.source_id ~ ?', '^[0-9]+$').order(id: :desc).first
bsuid_scope = wa_convs.where('contact_inboxes.source_id ~ ?', '^[A-Z]{2}\.')
bsuid_conv = bsuid_scope.order(id: :desc).first
puts "info whatsapp_conversations=#{wa_convs.count} bsuid_conversations=#{bsuid_scope.count} phone_test_conv=#{phone_conv&.display_id} (inbox #{phone_conv&.inbox_id}) bsuid_test_conv=#{bsuid_conv&.display_id} (inbox #{bsuid_conv&.inbox_id})"

# 6. API calls the FastAPI backends use (clone only)
if phone_conv && token
  d = phone_conv.display_id
  base = "/api/v1/accounts/#{phone_conv.account_id}/conversations"
  orig_labels = phone_conv.label_list.to_a
  calls = [
    ['list_conversations', :get, "#{base}?status=all&page=1"],
    ['get_conversation', :get, "#{base}/#{d}"],
    ['get_messages', :get, "#{base}/#{d}/messages"],
    ['private_note', :post, "#{base}/#{d}/messages", { content: 'clone rehearsal private note', private: true }],
    ['add_label', :post, "#{base}/#{d}/labels", { labels: orig_labels + ['clone-rehearsal'] }],
    ['restore_labels', :post, "#{base}/#{d}/labels", { labels: orig_labels }],
    ['set_priority', :post, "#{base}/#{d}/toggle_priority", { priority: 'urgent' }],
    ['status_pending', :post, "#{base}/#{d}/toggle_status", { status: 'pending' }],
    ['status_resolved', :post, "#{base}/#{d}/toggle_status", { status: 'resolved' }],
    ['status_open', :post, "#{base}/#{d}/toggle_status", { status: 'open' }],
    ['assign', :post, "#{base}/#{d}/assignments", { assignee_id: admin.id }],
    ['unassign', :post, "#{base}/#{d}/assignments", { assignee_id: nil }],
    ['typing_on', :post, "#{base}/#{d}/toggle_typing_status", { typing_status: 'on' }],
    ['typing_off', :post, "#{base}/#{d}/toggle_typing_status", { typing_status: 'off' }],
    ['profile', :get, '/api/v1/profile']
  ]
  calls.each do |name, verb, path, body|
    code = begin
      api.call(verb, path, body).code
    rescue StandardError => e
      e.class.to_s
    end
    check("api_#{name}", code.to_s.start_with?('2'), "http=#{code}")
  end
else
  check('api_calls', false, 'no phone conversation or token in clone')
end

# 7. Outbound sends through the normal API -> SendReplyJob -> provider path, captured by the stub.
stamp = Time.now.to_i
sends = {}
{ 'phone' => phone_conv, 'bsuid' => bsuid_conv }.each do |kind, conv|
  next check("send_#{kind}_created", false, 'no conversation of this kind in clone') unless conv && token

  marker = "CLONE-REHEARSAL-#{kind.upcase}-#{stamp}"
  res = api.call(:post, "/api/v1/accounts/#{conv.account_id}/conversations/#{conv.display_id}/messages",
                 { content: "#{marker} (stub only, never sent)", message_type: 'outgoing', private: false })
  id = (JSON.parse(res.body)['id'] rescue nil)
  check("send_#{kind}_created", res.code.to_s.start_with?('2') && id, "http=#{res.code}")
  sends[kind] = { id: id, marker: marker, source_id: conv.contact_inbox.source_id } if id
end
deadline = Time.now + 120
loop do
  done = sends.values.all? { |s| m = Message.find_by(id: s[:id]); m && (m.source_id.present? || m.status.to_s == 'failed') }
  break if done || Time.now > deadline

  sleep 3
end
log = begin
  JSON.parse(Net::HTTP.get(URI('http://cwclone-graph:8080/__log')))
rescue StandardError
  []
end
puts "info stub_requests_total=#{log.size}"
sends.each do |kind, s|
  m = Message.find_by(id: s[:id])
  req = log.find { |r| r['body'].to_s.include?(s[:marker]) }
  body = (JSON.parse(req['body']) rescue {}) if req
  puts "info #{kind}_message status=#{m&.status} source_id_set=#{m&.source_id.present?} external_error=#{mask(m&.content_attributes.to_h["external_error"])}"
  puts "info #{kind}_stub_request path=#{req ? mask(req['path']) : 'none'} payload=#{req ? mask_payload(req['body']) : 'none'}"
  check("send_#{kind}_reached_stub", !req.nil?)
  check("send_#{kind}_not_failed", m && m.status.to_s != 'failed', "status=#{m&.status}")
  next unless body

  if kind == 'bsuid'
    check('bsuid_payload_uses_recipient_not_to', body['recipient'].to_s == s[:source_id].to_s && !body.key?('to'),
          "recipient_matches_source_id=#{body['recipient'].to_s == s[:source_id].to_s} has_to=#{body.key?('to')}")
  else
    check('phone_payload_uses_to_not_recipient', body.key?('to') && !body.key?('recipient'),
          "has_to=#{body.key?('to')} has_recipient=#{body.key?('recipient')}")
  end
end

# 8. Attachments render from the copied storage
att = Attachment.joins(:message).where(messages: { inbox_id: [3, 4] }).order(id: :desc).limit(50).detect { |a| a.file.attached? }
if att
  exists = ActiveStorage::Blob.service.exist?(att.file.key)
  code = begin
    path = Rails.application.routes.url_helpers.rails_blob_path(att.file, only_path: true)
    r = http.get(path)
    r = http.get(URI(r['location']).request_uri) if r.code.to_s.start_with?('3') && r['location']
    r.code
  rescue StandardError => e
    e.class.to_s
  end
  check('attachment_served', exists && code.to_s == '200', "file_exists=#{exists} http=#{code}")
else
  puts 'CHECK WARN attachment_served no attached file found in inbox 3/4'
end

puts "CHECKS_FAILED=#{$fails}"
exit($fails.zero? ? 0 : 1)
