// Reads and adds events in the Mac's calendars (every account in the Calendar app) through
// EventKit. One JSON request on standard input, one JSON answer on standard output:
//   {"do": "calendars"}
//   {"do": "list", "from": "2026-12-09T00:00", "to": "2026-12-10T00:00"}
//   {"do": "add", "title": "...", "start": "...", "end": "...", "all_day": false,
//    "location": "", "calendar": ""}
// It never changes or deletes an existing event. Built by agenda.py with swiftc.
import EventKit
import Foundation

func out(_ o: [String: Any]) -> Never {
    let d = try! JSONSerialization.data(withJSONObject: o)
    FileHandle.standardOutput.write(d)
    exit(0)
}

let store = EKEventStore()
let sem = DispatchSemaphore(value: 0)
var granted = false
if #available(macOS 14.0, *) {
    store.requestFullAccessToEvents { ok, _ in granted = ok; sem.signal() }
} else {
    store.requestAccess(to: .event) { ok, _ in granted = ok; sem.signal() }
}
sem.wait()
if !granted {
    out(["ok": false, "error": "denied", "status": EKEventStore.authorizationStatus(for: .event).rawValue])
}

let input = FileHandle.standardInput.readDataToEndOfFile()
let req = ((try? JSONSerialization.jsonObject(with: input)) as? [String: Any]) ?? [:]
let fmt = DateFormatter()
fmt.locale = Locale(identifier: "en_US_POSIX")
fmt.dateFormat = "yyyy-MM-dd'T'HH:mm"
func date(_ key: String) -> Date? { fmt.date(from: req[key] as? String ?? "") }

switch req["do"] as? String ?? "" {
case "calendars":
    out(["ok": true, "calendars": store.calendars(for: .event).map {
        ["name": $0.title, "account": $0.source.title, "writable": $0.allowsContentModifications] as [String: Any]
    }, "default": store.defaultCalendarForNewEvents?.title ?? ""])
case "list":
    guard let a = date("from"), let b = date("to") else { out(["ok": false, "error": "bad dates"]) }
    let events = store.events(matching: store.predicateForEvents(withStart: a, end: b, calendars: nil))
        .sorted { $0.startDate < $1.startDate }
    out(["ok": true, "events": events.map {
        ["title": $0.title ?? "", "start": fmt.string(from: $0.startDate), "end": fmt.string(from: $0.endDate),
         "all_day": $0.isAllDay, "calendar": $0.calendar.title, "account": $0.calendar.source.title,
         "location": $0.location ?? ""] as [String: Any]
    }])
case "add":
    guard let a = date("start"), let b = date("end"), let title = req["title"] as? String, !title.isEmpty
    else { out(["ok": false, "error": "bad event"]) }
    let want = (req["calendar"] as? String ?? "").lowercased()
    let writable = store.calendars(for: .event).filter { $0.allowsContentModifications }
    let cal = (want.isEmpty ? nil : writable.first { $0.title.lowercased() == want }
               ?? writable.first { $0.title.lowercased().contains(want) || $0.source.title.lowercased().contains(want) })
        ?? (want.isEmpty ? store.defaultCalendarForNewEvents : nil)
    guard let calendar = cal else {
        out(["ok": false, "error": "no calendar", "calendars": writable.map { $0.title }])
    }
    let ev = EKEvent(eventStore: store)
    ev.title = title
    ev.startDate = a
    ev.endDate = b
    ev.isAllDay = req["all_day"] as? Bool ?? false
    if let place = req["location"] as? String, !place.isEmpty { ev.location = place }
    ev.calendar = calendar
    do { try store.save(ev, span: .thisEvent) } catch {
        out(["ok": false, "error": "save failed: \(error.localizedDescription)"])
    }
    out(["ok": true, "calendar": calendar.title, "account": calendar.source.title])
default:
    out(["ok": false, "error": "unknown request"])
}
