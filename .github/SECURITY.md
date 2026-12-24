# Security

## Report a problem

Please do not open a public issue for a security problem. Go to the **Security and quality** tab of this repository and choose **Report a vulnerability**. Only the maintainer can see it.

Say what you did, what happened and which version or commit you used. Do not include your own manifests, server names, passwords or keys.

This is a small project looked after in spare time, so a reply may take a few days. Fixes go into the newest version only.

## What counts

- The pipeline copying a file it should never copy, such as `.env`, a key or a compose file
- A secret value printed in a report, the console or a release bundle
- `install.sh` accepting a damaged or altered bundle, or writing outside the app folder
- Changing, deleting or backing up files outside the folders it was given

A test or scanner that misses a problem in your app is not a security problem in the pipeline by itself. Open a normal issue for that.
