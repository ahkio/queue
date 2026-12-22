The user is presented with a new checkbox "Asynchronous export" in the
export screen. When selected, the export is delayed in a background job.

When the file is ready, the user who executed the export receives an email
with a link to download the .csv or .xlsx file. Internal users are also
notified in their Discuss inbox with the same link, whatever their
notification preference. The file is deleted after the number of days set
in the `attachment.ttl` system parameter (7 by default).
