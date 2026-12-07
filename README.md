# arrbot

Discord bot for requesting and managing media on your "arr" stack.

# Features

- Request TV & Movue Series (Sonarr)
```
/request tv [NAME]
/request movies [NAME]
```
- Delete TV & Movies Series (Sonarr)
```
/delete tv [NAME]
/delete movie [NAME]
```
- View status of requests, including incomplete and complete (Sonarr & Radarr)
```
/status
```
- Remove incomplete requests (Sonarr & Radarr)
```
/request
```

- Notifications for completed downloads
- Discord Admin Approval
    - Set actions from users to be approved by designed admin users
    - Admin approval for deletion
    - Admin approval for requests
- User request tracking
    - Set limits for either number of GB of requests in a certain window of time
    - View number of requests each user makes
    - Users can query their requests and their status

