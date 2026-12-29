{
	"subject": {"commonName": {{ toJson .Token.sub }}, "organizationalUnit": "Phones"},
	"keyUsage": ["digitalSignature"],
	"extKeyUsage": ["clientAuth"]
}
