import requests
print('正在获取...')
response = requests.get('https://jsonplaceholder.typicode.com/posts/1')
data = response.json()
print('标题: ' + data['title'])
print('内容: ' + data['body'])
input('Press Enter to exit...')