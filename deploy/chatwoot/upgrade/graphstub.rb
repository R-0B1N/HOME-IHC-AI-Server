# Graph API stub for the rehearsal clone only. Answers every request with a fake WhatsApp
# success and remembers method, path (access_token stripped) and body. Headers (which carry
# the Authorization bearer) are never stored or printed. GET /__log returns what it saw.
require 'socket'
require 'json'
require 'time'

$stdout.sync = true
seen = []
server = TCPServer.new('0.0.0.0', 8080)
puts 'graph stub listening on :8080'
loop do
  client = server.accept
  begin
    request_line = client.gets.to_s
    verb, path, = request_line.split(' ')
    headers = {}
    while (line = client.gets) && line != "\r\n"
      k, v = line.split(':', 2)
      headers[k.to_s.strip.downcase] = v.to_s.strip
    end
    len = headers['content-length'].to_i
    body = len.positive? ? client.read(len).to_s : ''
    clean_path = path.to_s.gsub(/access_token=[^&]*/, 'access_token=REDACTED')
    if clean_path == '/__log'
      resp = seen.to_json
    else
      seen << { 'method' => verb, 'path' => clean_path, 'body' => body, 'at' => Time.now.utc.iso8601 }
      puts "stub got #{verb} #{clean_path.gsub(/\d{5,}/) { |d| "#{'*' * (d.size - 4)}#{d[-4..]}" }} body_bytes=#{body.bytesize}"
      resp = { messaging_product: 'whatsapp', contacts: [{ input: 'stub', wa_id: 'stub' }],
               messages: [{ id: "wamid.STUB#{seen.size}" }], data: [] }.to_json
    end
    client.write "HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: #{resp.bytesize}\r\nConnection: close\r\n\r\n#{resp}"
  rescue StandardError => e
    puts "stub error #{e.class}"
  ensure
    client&.close
  end
end
